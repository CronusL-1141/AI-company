scripts/update.py exactly as release v1.17.1 shipped it (git show v1.17.1:scripts/update.py).
The installer tests load it to drive the current install.py the way a machine
updating from that release does: the old updater, already in memory, pulls the
new tree and calls the new install functions with its old arguments. Do not edit.
