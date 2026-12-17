# Programs and the API

Programs drive terok through `terok api`, never by parsing the output of the
human commands.  The API is one method table: `terok api call` runs a method
from any process and any Python environment, and terok's own frontends call
the same functions in-process.

## Calling a method

```console
$ terok api describe                      # methods, schemas, errors, API version
$ terok api call ListProjects
{"result": [{"name": "demo", "security_class": "online", ...}]}
$ terok api call GetTask '{"project": "demo", "task": "g8rk6"}'
{"error": "TaskNotFound", "message": "project 'demo' has no task 'g8rk6'", "parameters": {"project": "demo", "task": "g8rk6"}}
$ terok api call --more WatchTasks '{"project": "demo"}'
{"result": [...]}
{"result": [...]}
```

- The parameters are one JSON object; `-` reads it from stdin, which keeps a
  secret off the command line.
- stdout carries JSON only, one object per line: `{"result": …}`, or a single
  `{"error": "<Name>", "message": "…", "parameters": {…}}`.
- With `--more`, events arrive first as `{"event": …}` lines (warnings are
  `{"event": {"kind": "warning", …}}`), and a streaming method such as
  `WatchTasks` writes one `{"result": …}` line per reply.  A streaming method
  needs `--more`.
- stderr is for people: progress, and the output of podman and git.  Read
  stdout and the exit code; never parse stderr.
- The exit code is 0 for a result and the error's own code otherwise, the
  same code the human command exits with.

## Versions

`terok api describe` reports the API version.  It is the table's own number,
independent of terok's, and changes only when the table changes.  Until 1.0.0
a breaking change bumps the minor version and an addition bumps the patch.  A
client states the version it was written for and stops when terok reports a
different minor or an older patch.

Python code in terok's own environment may also import `terok.lib.api`.  That
surface serves terok's frontends: it may change in a minor release of terok,
never in a patch, so such a program pins terok's minor version.

## Tasks stay plain podman containers

Every task reports its podman container (`TaskInfo.container`).  A program may
carry on with plain podman, for example `podman exec` into a running task;
terok does not sit between a client and its containers.
