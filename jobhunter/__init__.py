"""jobhunter: the job-hunter pipeline package.

Modules:
- jobhunter.root            repo-root resolution (JOB_HUNTER_ROOT env var)
- jobhunter.runner          generic collector runner CLI (main(argv) -> int)
- jobhunter.collectors      collector discovery / contract / loading
- jobhunter.remotejobdaily  RemoteJobDaily library (source, search index,
                            pipeline)
- jobhunter.evalpipeline    stage-2 location evaluator (CLI, downloader,
                            AI, export)

Install with ``pip install -e .`` (see README). The repo root is provided
at runtime via the JOB_HUNTER_ROOT environment variable, never inferred
from this package's file location.
"""
