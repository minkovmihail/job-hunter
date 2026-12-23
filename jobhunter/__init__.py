"""jobhunter: the job-hunter pipeline package.

Modules: jobhunter.root (repo-root resolution via JOB_HUNTER_ROOT),
jobhunter.runner (generic collector runner CLI), jobhunter.collectors
(collector discovery/contract), jobhunter.remotejobdaily (RemoteJobDaily
library), jobhunter.evalpipeline (stage-2 location evaluator).

The repo root is provided at runtime via the JOB_HUNTER_ROOT environment
variable, never inferred from this package's file location.
"""
