# This house's own Grafana boards

HMC draws what every house has: the HMC board (Grafana's home), HMC Infra and one board per app.
A board for something only this house has (a home automation box, a printer, a particular
router) is a **site board**: a JSON file in this folder. The House checks you accept in HMC
(System, House checks) are drawn on it too, below its own panels.

## Add one

1. In Grafana, build the board as you like (New, Dashboard) and save it anywhere.
2. Open it, then Share (or Export), Export, Export as JSON, and switch **Export for sharing
   externally** off. Save the file.
3. In the file, set `"uid"` to a short name (`hmaut`) and `"title"` to the name you want
   (`HMAut`). Set `"id"` to `null`. A uid starting with `hmc-` is HMC's and is refused.
4. Put the file here as `<uid>.json`: in HMC, Files, open the `data` root, then
   `grafana/provisioning/dashboards/site/`, and upload it.
5. Within five minutes HMC writes it into the **HMC site** folder and links it from the HMC and
   HMC Infra boards. Delete the copy you built in step 1.

## Change or remove one

Change the file and HMC writes the board again at its next check; delete the file and the board
and its links go. A change made in Grafana itself is overwritten, so make it in the file.

## Where the House checks go

On the first board by file name. With no file here, HMC makes a board titled Site for them.

## Keep it to this house

- Draw only what no HMC board draws already: HMC, its apps, the host and its containers are
  covered.
- An alert goes into Grafana's `provisioning/alerting/`, or is accepted as a House check.
- The file is carried by HMC's declarations with Grafana's other configuration. Never put a
  password or token in it.
