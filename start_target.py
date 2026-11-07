"""Container entry point; creates only target-owned sample attachments."""

from pathlib import Path

from invoice_lab import main

files = Path("/state/attachments")
files.mkdir(exist_ok=True)
(files / "receipt.txt").write_text("receipt")
Path("/state/fixture.txt").write_text("target-owned-traversal-canary")
main()
