# Removing the map copy that a killed import leaves

An import that reads a map layer copies it to a folder `map-layer-*` in the container's `/tmp`
(`counties/common/map_layers.py`). The import deletes the folder when it ends, also after an error or Ctrl-C.
When its process is ended by SIGKILL or SIGTERM, the folder stays, and no later import removes it. For
Brazoria it takes about 1.2 GB.

## Why this is out of scope

The copy costs only disk space, for a limited time, and no import reads it again.

- **It goes with the container.** A deploy that rebuilds the image replaces the containers, and `/tmp`
  with them. Only a deploy that changes no runtime file, or a plain restart, keeps it.
- **Copies do not pile up by themselves.** A killed import keeps its county reserved. Every later import
  of that county is refused until an operator recovers the county writer.
- **It stops no import.** Without room for a copy, an import reads the layer in place and logs a warning.
- **The same kill leaves more, on purpose.** The extracted files of the import stay under `.imports/`,
  about 10 GB for Brazoria, until a source cleanup at least 90 days later or an operator removes them.

To free the space sooner, look in the container where the import ran. When no import runs there, delete
`/tmp/map-layer-*`.

A removal by the next import would need a way to tell a dead folder from a live one, because imports of two
counties can run in one container. Each import can hold a `flock` on its own folder, and a new import then
removes only the folders that it can lock. That was tried and worked, in about 30 lines, but the fault is not
worth them. Age and process id are weaker signs: an import can be slow, and a process id is used again.

The first load of #690 is different: it is to start again by itself after a kill, in the same container, so
copies can pile up there. #705 gives it a container of its own. It can delete the folders there as it starts,
because nothing else should import in that container.

What would change this decision: such folders that fill the disk of the live site, or another import that
starts again by itself after a kill.

## Prior requests

- #763: "A killed worker leaves a copy of a map file in the container". It was reproduced there with a
  Brazoria import command and with a Harris import in a Celery worker.
