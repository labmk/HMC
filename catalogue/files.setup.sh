# FileBrowser's settings, the form HMC shows on its app page (S7a D5a, catalogue/files.yaml).
#
# Runs as `sh -c` inside the product's own image, in a one-off container on the app's data volume.
# The one setting is the list of further host folders, one `<name> <folder>` per line, kept in
# $D/mounts. HMC reads it at the app's next update, checks it again against the folders the entry
# allows, mounts each and writes the sources to config.yaml (app/mounts.py); this script only
# checks the shape, so a typo is refused here and not at the update. The image has busybox and no
# python or jq, so the request is read with sed: every line is matched against a pattern without
# quotes or backslashes first, which keeps both the parsing and the JSON written back safe.
#
# One request as JSON on stdin, one answer as JSON on stdout.
D=/home/filebrowser/data
req=$(cat | tr -d '\n')
lines() {  # a JSON list of strings, one per line
  printf '%s' "$req" | sed -n "s/.*\"$1\": *\[\([^]]*\)\].*/\1/p" | tr ',' '\n' \
    | sed 's/^ *"//; s/" *$//' | grep -v '^$'
}
jlist() { sed 's/.*/"&"/' | tr '\n' ',' | sed 's/,$//'; }
fail() { printf '{"error": "%s"}\n' "$1"; exit 0; }
LINE='^[A-Za-z][A-Za-z0-9_-]\{0,23\} /[A-Za-z0-9._/-]\{1,127\}$'
op=$(printf '%s' "$req" | sed -n 's/.*"op": *"\([^"]*\)".*/\1/p')
case $op in
  read)
    printf '{"fields": [
 {"name": "folders", "kind": "lines", "label": "More folders", "hint": "One per line: a name, a space, the folder on this host, such as Photos /data/pics. Resilio is always there. Applies at the next update.", "value": [%s]}
]}\n' "$([ -f $D/mounts ] && grep -v '^#' $D/mounts | grep . | jlist)" ;;
  save)
    new=$(lines folders)
    [ "$(printf '%s\n' "$new" | grep -c .)" -le 5 ] || fail "at most 5 folders"
    [ -z "$new" ] || ! printf '%s\n' "$new" | grep -vq "$LINE" || fail "each line is a name, a space and a folder, such as Photos /data/pics"
    printf '%s\n' "$new" | grep -q '\.\.\|//' && fail "a folder has no .. or double slash"
    printf '%s\n' "$new" | grep . > $D/mounts.new || : > $D/mounts.new
    mv $D/mounts.new $D/mounts
    printf '{"ok": true, "message": "Saved. The folders are checked and added at the next update."}\n' ;;
  *) fail "unknown request" ;;
esac
