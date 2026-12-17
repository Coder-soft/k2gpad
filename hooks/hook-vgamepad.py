# vgamepad connects to ViGEmBus at import time, so PyInstaller's
# --collect-all cannot import it on a build machine without the driver.
# Collect its data files (ViGEmClient.dll and the bundled ViGEmBus MSI)
# without executing the package.
from PyInstaller.utils.hooks import collect_data_files

datas = collect_data_files("vgamepad")
