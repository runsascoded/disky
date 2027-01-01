"""`disk_tree`, the engine's import name before the rename: every `disk_tree.X` is `disky.X`, and `python -m disk_tree`
runs `disky` (`disky.renamed`)."""
from disky.renamed import alias

alias(__name__, "disky")
