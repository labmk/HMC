# The CI runner's settings, the form HMC shows on its app page (S7a D5a, catalogue/ci.yaml).
#
# Runs as `sh -c` inside the Forgejo runner's own image, in a one-off container on the app's
# data volume, so it works before the runner is registered (the daemon exits without
# /data/.runner). Registration goes through the product's own `forgejo-runner register`.
# The image has busybox and no python or jq, so the request is read with sed: every value
# this form takes is checked against a pattern without quotes or backslashes first, which
# keeps both the parsing and the JSON written back safe.
#
# One request as JSON on stdin, one answer as JSON on stdout. The registration token is used
# once and never stored or answered; the runner's own token stays in /data/.runner.
D=/data
req=$(cat | tr -d '\n')
field() { printf '%s' "$req" | sed -n "s/.*\"$1\": *\"\([^\"]*\)\".*/\1/p"; }
lines() {  # a JSON list of strings, one per line
  printf '%s' "$req" | sed -n "s/.*\"$1\": *\[\([^]]*\)\].*/\1/p" | tr ',' '\n' \
    | sed 's/^ *"//; s/" *$//' | grep -v '^$'
}
jlist() { sed 's/.*/"&"/' | tr '\n' ',' | sed 's/,$//'; }
fail() { printf '{"error": "%s"}\n' "$1"; exit 0; }
URL='^https\?://[A-Za-z0-9.:/_-]*$'
LABEL='^[a-z0-9_-]*:docker://[A-Za-z0-9./:_@-]*$'

[ -f $D/labels ] || echo 'docker:docker://node:22-bookworm' > $D/labels
op=$(field op)
case $op in
  read)
    if [ -f $D/.runner ]; then
      name=$(sed -n 's/.*"name": *"\([^"]*\)".*/\1/p' $D/.runner)
      addr=$(sed -n 's/.*"address": *"\([^"]*\)".*/\1/p' $D/.runner)
      items="{\"id\": \"runner\", \"label\": \"$name on $addr\"}"
    fi
    printf '{"fields": [
 {"name": "runner", "kind": "list", "label": "Registration", "items": [%s], "empty": "Not registered: set the forge address, then register with a token."},
 {"name": "instance", "kind": "lines", "label": "Forge address", "hint": "One line, such as https://git.example.org", "value": [%s]},
 {"name": "labels", "kind": "lines", "label": "Labels", "hint": "One per line, name:docker://image; a workflow runs-on the name", "value": [%s]},
 {"name": "register", "kind": "action", "label": "Register", "input": "Registration token (forge: Settings, Actions, Runners)", "pattern": "^[A-Za-z0-9]{20,80}$", "button": "Register", "hint": "Replaces an earlier registration"}
]}\n' "${items:-}" "$( [ -f $D/instance ] && jlist < $D/instance)" "$(jlist < $D/labels)" ;;
  save)
    inst=$(lines instance); lab=$(lines labels)
    [ "$(printf '%s\n' "$inst" | grep -c .)" -le 1 ] || fail "one forge address"
    [ -z "$inst" ] || printf '%s\n' "$inst" | grep -q "$URL" || fail "the forge address is a http(s) URL"
    [ -n "$lab" ] || fail "at least one label"
    printf '%s\n' "$lab" | grep -vq "$LABEL" && fail "a label is name:docker://image"
    if [ -n "$inst" ]; then printf '%s\n' "$inst" > $D/instance; else rm -f $D/instance; fi
    printf '%s\n' "$lab" > $D/labels
    printf '{"ok": true, "message": "Saved. Register again for new labels to reach the forge."}\n' ;;
  register)
    tok=$(field value)
    printf '%s' "$tok" | grep -q '^[A-Za-z0-9]\{20,80\}$' || fail "a registration token is letters and digits"
    [ -s $D/instance ] || fail "set the forge address first"
    # register retries a refused token forever, hence the timeout; the old registration
    # comes back when it fails, so a typo does not unregister a working runner
    cd $D && { [ ! -f .runner ] || mv .runner .runner.old; }
    timeout 60 forgejo-runner register --no-interactive --instance "$(cat instance)" --token "$tok" \
      --name "${HOSTNAME:-hmc}-runner" --labels "$(tr '\n' ',' < labels | sed 's/,$//')" >&2 2>&1 \
      && [ -f .runner ] || { [ ! -f .runner.old ] || mv .runner.old .runner
                             fail "the forge refused the registration or did not answer in 60 s"; }
    rm -f .runner.old
    printf '{"ok": true, "message": "Registered", "restart": true}\n' ;;
  *) fail "unknown op" ;;
esac
