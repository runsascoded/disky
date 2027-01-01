"""`dt_cloud`, the cloud overlay's import name before the rename: every `dt_cloud.X` is `disky_cloud.X`, and
`python -m dt_cloud.X` runs it (`disky.renamed`). Commands an image runs still name it this way (`append_runner.IMAGE_PKG`):
every image answers to it, whichever side of the rename it was built on."""
from disky.renamed import alias

alias(__name__, "disky_cloud")
