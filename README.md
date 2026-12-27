# Minecraft Offline Launcher

A Windows Minecraft offline launcher built with Python and tkinter, powered by
[minecraft-launcher-lib](https://github.com/JakobDev/minecraft-launcher-lib).
It brings offline launching, version management, resource discovery, and crash
monitoring together in one desktop application.

## Download

**[MinecraftLauncherSetup.exe](MinecraftLauncherSetup.exe)** (about 11.3 MB)

The installer checks for Python 3.10+ with `tkinter`, `minecraft_launcher_lib`
and `requests`. If everything is already available it is reused directly.
If dependencies are missing, an isolated virtual environment is created and
the bundled wheels are installed offline. If no suitable Python exists, the
official Python 3.13.7 installer is downloaded on demand (with SHA-256
verification) and used to build that virtual environment.

### Download mirrors

- **China Mobile Cloud Drive (中国移动云盘)**:
  [MinecraftLauncherSetup.exe](https://yun.139.com/shareweb/#/w/i/2zZhqg70LbJhi)
  For easier access on a phone, open the share text in the China Mobile
  Cloud Drive mobile app. The file is identical to the one in this repository
  (SHA-256: `aaaa1820b115f5c11035602630bd1cc9c6d1eb2b8fdd6e91b42cc601a67dfa64`).

## Features

- 🎮 **Offline launching** — configure username, version, Java path, and maximum
  memory; settings are remembered automatically.
- 📥 **Version downloads** — install vanilla and Fabric versions with separate
  progress indicators for each stage.
- 🧩 **Mod resources** — search and download mods, resource packs, shaders, and
  data packs from Modrinth or CurseForge, with paginated results.
- 🔗 **Automatic dependencies** — recursively install required dependencies while
  preventing cycles and skipping files that already exist.
- 🔍 **Chinese search** — match Chinese keywords against a local translation table,
  rank results by relevance, and pin matched entries.
- 📄 **Data pack installation** — place data packs directly into the `datapacks`
  folder of a selected save.
- 🛡️ **Crash monitoring** — keep checking the game process and crash reports while
  the game is running; show a copyable crash log window when a crash is detected.
  A copy is saved to `.minecraft/launcher-crash-reports/`.
- ⚡ **Performance options** — optional G1GC tuning flags, configurable game memory,
  and elevated process priority, plus a live runtime/memory status line.
- 💾 **Installer** — detects or installs the required Python environment before
  installing the launcher itself, and creates desktop/start menu shortcuts.

## Tech Stack

Python 3.13 · tkinter · minecraft-launcher-lib · requests · PyInstaller

## Run from source

Requirements: Windows 10/11 x64, Python 3.10+.

```powershell
pip install -r requirements.txt
python gui_launcher.py
```

### Game directory

The launcher uses `%APPDATA%\.minecraft` by default. To point it at a custom
game directory, either set an environment variable or create a
`launcher_settings.json` file next to `gui_launcher.py`:

```powershell
$env:MCL_MC_DIR = "D:\Games\.minecraft"
python gui_launcher.py
```

```json
{
  "mc_dir": "D:\\Games\\.minecraft"
}
```

`MC_DIR` is also accepted as an environment variable. Username, version, Java
path, memory options, and the optional CurseForge API key are stored locally in
`launcher_config.json` inside the chosen game directory.

## Installer notes

- Double-click `MinecraftLauncherSetup.exe`, or run silent mode:
  `MinecraftLauncherSetup.exe --silent --install-dir "D:\MyLauncher" --no-shortcuts`
- The prebuilt installer is not commercially code-signed, so Windows SmartScreen
  may show an "Unknown publisher" warning.
- On a machine without a suitable Python, the first install needs internet access
  to download the official Python 3.13.7 installer (verified against
  `B12E2E82461AC8E51FC43289050BC8EB937A32D84CE4D242E2C88258C37CF2BB`).
- Install logs are written to `<install directory>\install.log`.

## Tests

```powershell
python tests_launcher.py
```

The suite runs offline in temporary directories and covers downloads, search
pagination, dependency resolution, staged progress, crash handling, and
performance option wiring.

## License

MIT — see [LICENSE](LICENSE).

`WikiEntries.txt` is the local translation table used for Chinese keyword
matching. Minecraft is a trademark of Mojang Studios; this project is not
affiliated with or endorsed by Mojang or Microsoft.
