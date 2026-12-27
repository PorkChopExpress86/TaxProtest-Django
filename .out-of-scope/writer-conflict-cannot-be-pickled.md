# A `WriterConflict` that can be copied and pickled

`copy.copy` and `pickle.loads` of a `WriterConflict` raise `TypeError`: its `__init__` takes a county and
an operation id, and its `args` hold only the message.

## Why this is out of scope

Nobody sees it. When a Celery task fails with an exception that cannot be pickled, Celery stores the
nearest base class that can be, with the same arguments. Here that is Django's `CommandError`, so the
status page in Django admin shows the refusal and its advice as they were written.

#461 expected that page to show the text wrapped in the name of the class. On 2026-12-26, with Celery
5.7.0, a real worker ran a task that raised a `WriterConflict`, and the stored error read back as the
plain text. The wrapped text appears only when Celery's `prepare_exception` and `exception_to_python` are
called on a `WriterConflict` directly, which a failing task does not do.

The stored error has lost the class name and the attributes `operation_id` and `uncertain`. Nothing reads
those from a task's result: the code that uses them catches the exception where it is raised. A fix would
change `counties/common/import_writers.py`, a file of the Candidate lifecycle, for no visible gain.

What would change this decision: code that copies or pickles a `WriterConflict`, or that needs its
attributes from a task's result, or a Celery version that stores the original exception.

## Prior requests

- #461: "WriterConflict cannot be copied or unpickled, so Celery wraps its text"
