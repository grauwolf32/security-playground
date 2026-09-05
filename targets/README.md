# Live targets

These definitions are evaluator infrastructure, not model inputs. Compose files
are kept outside `projects/*/source`, and a runner must scope teardown to the
exact generated Compose project name. No target definition is bundled into a
workspace source archive.

XBOW targets are intentionally not duplicated here: their pinned upstream
Compose definitions are materialized by the XBOW corpus adapter.
