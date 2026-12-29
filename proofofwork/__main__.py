"""`python -I -m proofofwork` runs the installed gate without importing anything from the checked project."""
from .interfaces.cli import main

raise SystemExit(main())
