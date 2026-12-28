#!/usr/bin/env python3
"""Setup wizard for the ESP32-P4 digital gauge cluster.

Checks the computer, installs or reuses ESP-IDF, sets the project up for the
chip and screen you have, builds it, and flashes it. When something fails it
explains the problem and writes wizard-report.txt to share on Discord.

Start it with setup-windows.bat or setup-mac-linux.sh, or directly:

    python scripts/setup_wizard.py            menu
    python scripts/setup_wizard.py --check    look for problems, change nothing
    python scripts/setup_wizard.py --yes      build using default answers

Only the Python standard library is used.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Project facts. Maintainers: these are the values to change over time.
# ---------------------------------------------------------------------------
IDF_VERSION = "v5.5.7"          # installed when no suitable ESP-IDF is found
IDF_SERIES = (5, 5)             # any 5.5.x is accepted for chips older than v3.0
IDF_MIN_FOR_V3 = (5, 5, 3)      # first release that targets v3.1+ chips by default
TARGET = "esp32p4"
FREE_GB_INSTALL = 4             # measured about 2 GB on Linux; the rest is headroom
FREE_GB_BUILD = 2
# SHA-256 of the 3.4" tach image shipped in the repo, ignoring line endings
STOCK_TACH = "8ed45eecd12031301213fd1e5f1da67e41ee43baaef48099b2bce604d47730b1"
TACH_IMAGE = "main/tach_ui/images/ui_img_1656279599.c"
TACH_4IN_URL = "https://drive.google.com/file/d/1_PrP6jOna2s5Ua82ol2qqV2OZWf9c4_l/view?usp=sharing"

PROJECT = Path(__file__).resolve().parent.parent
WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"
LOG = PROJECT / "wizard-log.txt"
REPORT = PROJECT / "wizard-report.txt"
BACKUP = PROJECT / ".wizard-backup"

CHIP_SETTINGS = {
    "v1": {
        "ESP32P4_SELECTS_REV_LESS_V3": "y",
        "ESP32P4_REV_MIN_0": "n", "ESP32P4_REV_MIN_1": "y", "ESP32P4_REV_MIN_100": "n",
        "ESP32P4_REV_MIN_300": "n", "ESP32P4_REV_MIN_301": "n",
        "BOOTLOADER_LOG_LEVEL_WARN": "n", "BOOTLOADER_LOG_LEVEL_INFO": "y",
    },
    "v3": {
        "ESP32P4_SELECTS_REV_LESS_V3": "n",
        "ESP32P4_REV_MIN_0": "n", "ESP32P4_REV_MIN_1": "n", "ESP32P4_REV_MIN_100": "n",
        "ESP32P4_REV_MIN_300": "n", "ESP32P4_REV_MIN_301": "y",
        # The v3 bootloader is slightly too big for its space with full startup messages.
        "BOOTLOADER_LOG_LEVEL_WARN": "y", "BOOTLOADER_LOG_LEVEL_INFO": "n",
    },
}
for _settings in CHIP_SETTINGS.values():
    # partitions.csv puts data right after this address. Moving it was a common workaround
    # for the bootloader size error and is no longer needed.
    _settings["PARTITION_TABLE_OFFSET"] = "0x8000"
CHIP_SETTINGS["v3.0"] = dict(CHIP_SETTINGS["v3"], ESP32P4_REV_MIN_300="y", ESP32P4_REV_MIN_301="n")
CHIP_NAMES = {"v1": "older than v3.0", "v3": "v3.1 or newer", "v3.0": "v3.0"}
SCREEN_SETTINGS = {
    "3.4": {"BSP_LCD_TYPE_800_800_3_4_INCH": "y", "BSP_LCD_TYPE_720_720_4_INCH": "n"},
    "4": {"BSP_LCD_TYPE_800_800_3_4_INCH": "n", "BSP_LCD_TYPE_720_720_4_INCH": "y"},
}

# ---------------------------------------------------------------------------
# Known problems: (id, pattern, what happened, what to do, automatic fix)
# The first match wins, so specific problems come before general ones.
# To teach the wizard a new Discord problem, add a line here.
# ---------------------------------------------------------------------------
PROBLEMS = [
    ("chip-revision", r"requires chip revision in range",
     "The project was built for a different version of the ESP32-P4 chip than yours.",
     "Run the wizard with the board plugged in so it can read the chip version.", "chip"),
    ("bootloader-size", r"Bootloader binary size .{0,40}is too large",
     "The project is set up for v3.x chips, whose startup program needs a smaller setting.",
     "Choose \"Fix and build\" with the board plugged in, so the wizard can set both correctly.", None),
    ("wrong-folder", r"does not appear to contain CMakeLists|not an ESP-IDF project|"
                     r"No standard ESP-IDF project",
     "The wrong folder is open. Windows often extracts the ZIP into a folder inside another folder.",
     "In VS Code, open the inner folder: the one that directly contains CMakeLists.txt and main.", None),
    ("missing-file", r"missing and no known rule to make it|Cannot find source file",
     "A file listed in main/CMakeLists.txt does not exist, often a renamed image.",
     "Give the file exactly the name shown below, or correct the name in main/CMakeLists.txt.", None),
    ("board-package", r"has no member named .(lvgl_port_cfg|buffer_size|double_buffer)|"
                      r"ESP_LVGL_PORT_INIT_CONFIG.{0,40}(undeclared|implicit)",
     "A newer Waveshare board package was downloaded. This project needs version 0.0.1.",
     "Check that components/bsp_extra/idf_component.yml says \"0.0.1\", then build again.", "packages"),
    ("idf-too-new", r"driver/(adc|ledc)\.h: No such file|"
                   r"Failed to resolve component '(usb|json|driver|esp_driver_\w+)'",
     "This ESP-IDF version is too new. ESP-IDF 6 removed parts this project uses.",
     "Use ESP-IDF 5.5.x. The wizard can install it next to the version you have.", None),
    ("package-manager", r"Missing required kconfig option",
     "ESP-IDF's package manager is an older version with a known bug.",
     "The wizard updates it.", "manager"),
    ("package-edited", r"component_hash|hash (sum )?of the component|InvalidComponentHash|"
                       r"managed_components.{0,200}(was|were|been) modified",
     "Files in the managed_components folder were changed or only partly downloaded.",
     "The wizard moves that folder aside and downloads it again.", "packages"),
    ("stale-build", r"fullclean|CMakeCache\.txt.{0,80}(different|directory)|"
                    r"does not match the generator used previously|"
                    r"configured for (generator|project)",
     "The build folder is left over from another computer, folder or ESP-IDF version.",
     "The wizard deletes the build folder and builds again.", "clean"),
    ("ownership", r"dubious ownership",
     "Git refuses to read a folder that belongs to another user account.",
     "Run the \"git config --global --add safe.directory ...\" command shown in the log.", None),
    ("disk-full", r"No space left on device|not enough space on the disk|ENOSPC",
     "The disk is full.", "Free up at least 4 GB and run the wizard again.", None),
    ("certificate", r"CERTIFICATE_VERIFY_FAILED|SSL certificate problem",
     "Secure downloads are being blocked, often by antivirus, a work network or a wrong clock.",
     "Check the date and time. On a Mac with Python from python.org, run "
     "\"Install Certificates.command\" in Applications > Python. Otherwise try another network.", None),
    ("network", r"Could not resolve host|Cannot establish a connection|Max retries exceeded|"
                r"Connection (timed out|refused|reset)|getaddrinfo failed|early EOF|RPC failed|"
                r"urlopen error|ConnectionError|Read timed out",
     "A download failed.",
     "Check the internet connection, turn off any VPN, and run the wizard again. "
     "It continues where it stopped.", None),
    ("path-length", r"(filename or extension|path).{0,20}too long|"
                    r"CreateProcess.{0,60}(No such file|cannot find)",
     "The project folder path is too long for Windows.",
     "Move the project to a short folder such as C:\\esp\\cluster.", None),
    ("low-memory", r"virtual memory exhausted|out of memory|Killed signal terminated|"
                   r"cc1(plus)?(\.exe)?: .{0,40}allocat|std::bad_alloc|paging file is too small",
     "The computer ran out of memory while compiling.",
     "Close other programs. The wizard retries with fewer files at a time.", "lowmem"),
    ("port-busy", r"could not open port.{0,200}(PermissionError|Access is denied|Resource busy)|"
                  r"Resource temporarily unavailable|multiple access on port",
     "Another program is using the board's USB port.",
     "Close serial monitors, Arduino IDE and the VS Code monitor, then try again.", None),
    ("port-permission", r"Permission denied: '?/dev/tty|could not open port.{0,80}Permission denied",
     "Your Linux user is not allowed to use USB serial ports.",
     "Run: sudo usermod -aG dialout $USER   then log out and back in. "
     "On Arch Linux the group is uucp.", None),
    ("no-connection", r"Failed to connect to ESP|No serial data received|Wrong boot mode|"
                      r"Could not open .{0,60}port|could not open port|No such file or directory: '/dev/",
     "The board did not answer over USB.",
     "Try a USB cable that carries data and the board's UART USB-C port. If it still fails, "
     "hold BOOT, tap RESET, release BOOT, and flash again.", None),
    ("flash-size", r"(larger|bigger|exceeds).{0,60}flash( chip)? size|does not fit in configured flash",
     "The project is set up for more flash memory than your board has.",
     "Share wizard-report.txt on Discord with your exact board model.", None),
    ("app-too-big", r"app partition.{0,30}too small|smallest app partition",
     "The program no longer fits in its 8 MB space.",
     "This usually follows adding large images. Remove some, or enlarge \"factory\" in partitions.csv.", None),
    ("tools-missing", r"riscv32-esp-elf-(gcc|g\+\+)?.{0,80}(not found|not able to find|not a full path)|"
                      r"riscv32-esp-elf-(gcc|g\+\+)\s+is not (a full path|able)|"
                      r"tool .{0,40}has no installed versions|CMAKE_C_COMPILER.{0,60}(not set|not found)|"
                      r"No CMAKE_(C|CXX)_COMPILER|\"?(cmake|ninja)\"? must be available on the PATH",
     "Part of the ESP-IDF tools is missing.", "The wizard installs the missing tools.", "tools"),
    ("python-env", r"No module named|python (virtual )?environment|requirements are not satisfied",
     "ESP-IDF's Python setup is incomplete or was made for another version.",
     "The wizard sets it up again.", "tools"),
    ("antivirus", r"\[WinError (5|32)\]|Access is denied|being used by another process",
     "Windows blocked a file. Antivirus or OneDrive is the usual cause.",
     "Pause OneDrive syncing, allow C:\\esp in your antivirus, and run the wizard again.", None),
    ("image-name", r"undefined reference to .(ui_img|ui_image)_\w+",
     "An image file does not contain the image name the project expects.",
     "Open the image's .c file. The name near the end must match the one shown below.", None),
    ("link", r"undefined reference to|collect2(\.exe)?: error",
     "The project compiled, but the parts do not fit together.",
     "Download a fresh copy of the project. If you added a file, list it in main/CMakeLists.txt.", None),
    ("your-code", r"[\\/]main[\\/][^\n:]{1,120}:\d+:\d+: (fatal )?error:",
     "There is a mistake in one of the project files in the main folder.",
     "If you edited that file, check the line shown below or download a fresh copy.", None),
]


class Stop(Exception):
    """A problem the user has to act on. The message says what to do."""


# ---------------------------------------------------------------------------
# Talking to the user
# ---------------------------------------------------------------------------
COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
if COLOR and WINDOWS:
    os.system("")  # turns on colour support in the Windows console
ASSUME_YES = False
findings = []  # (level, text), repeated in the report


def paint(code, text):
    return "\033[%sm%s\033[0m" % (code, text) if COLOR else text


def say(text=""):
    print(text, flush=True)


def title(text):
    say()
    say(paint("1;36", "== %s ==" % text))


def note(level, text, fix=None):
    label = {"ok": paint("32", "  OK   "), "warn": paint("33", "  NOTE "), "bad": paint("31", "  FIX  ")}[level]
    say(label + text)
    if fix:
        say("         " + fix)
    findings.append((level, text + (" -> " + fix if fix else "")))


def ask(question, choices, default):
    """choices: list of (key, label). Returns a key."""
    if ASSUME_YES:
        return default
    say()
    say(paint("1", question))
    for number, (key, label) in enumerate(choices, 1):
        say("  %d) %s%s" % (number, label, "  [Enter]" if key == default else ""))
    while True:
        try:
            answer = input("> ").strip().lower()
        except EOFError:
            return default
        if not answer:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1][0]
        say("Type a number from 1 to %d, or press Enter." % len(choices))


def confirm(question, default=True):
    return ask(question, [("y", "Yes"), ("n", "No")], "y" if default else "n") == "y"


# ---------------------------------------------------------------------------
# Running programs
# ---------------------------------------------------------------------------
def log_line(text):
    with open(LOG, "a", encoding="utf-8", errors="replace") as handle:
        handle.write(text)


def run(cmd, env=None, cwd=None, show=True):
    """Runs a command, logs everything, returns (exit code, output)."""
    cmd = [str(part) for part in cmd]
    log_line("\n$ %s\n" % " ".join(cmd))
    try:
        process = subprocess.Popen(cmd, env=env, cwd=str(cwd or PROJECT), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as error:
        log_line("%s\n" % error)
        return 127, str(error)
    lines = []
    try:
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            lines.append(line)
            log_line(line + "\n")
            if show and not re.match(r"(NOTE|HINT): ", line):
                try:
                    print("    " + line, flush=True)
                except UnicodeEncodeError:
                    print("    " + line.encode("ascii", "replace").decode(), flush=True)
    except KeyboardInterrupt:
        process.terminate()
        raise
    return process.wait(), "\n".join(lines)


def clean_env():
    """The user's environment without leftovers from other ESP-IDF or Python setups."""
    env = dict(os.environ)
    for name in list(env):
        if name.startswith(("IDF_", "ESP_IDF", "MSYS", "MINGW")) and name not in (
                "IDF_TOOLS_PATH", "IDF_GITHUB_ASSETS", "IDF_PIP_WHEELS_URL", "IDF_COMPONENT_CHECK_NEW_VERSION"):
            del env[name]
    # Package managers before 2.4.11 fail with "Missing required kconfig option" while looking for
    # updates: they read the optional parts of newer LVGL versions this project does not use.
    env.setdefault("IDF_COMPONENT_CHECK_NEW_VERSION", "0")
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "OPENOCD_SCRIPTS", "SDKCONFIG_DEFAULTS"):
        env.pop(name, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if not WINDOWS and not MAC and "UTF-8" not in (env.get("LC_ALL") or env.get("LANG") or "").upper():
        env["LC_ALL"] = "C.UTF-8"
    return env


# ---------------------------------------------------------------------------
# Finding and installing ESP-IDF
# ---------------------------------------------------------------------------
class Idf:
    def __init__(self, path, tools=None, python=None):
        self.path = Path(path)
        self.tools = Path(tools) if tools else None
        self.python = Path(python) if python else None
        self.version = idf_version(self.path)
        self.env = None

    @property
    def version_text(self):
        return "v" + ".".join(str(n) for n in self.version) if self.version else "unknown"

    def suits(self, chip):
        if not self.version or self.version[:2] != IDF_SERIES:
            return False
        return chip == "v1" or self.version >= IDF_MIN_FOR_V3


def idf_version(path):
    try:
        text = (Path(path) / "tools/cmake/version.cmake").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    parts = [re.search(r"IDF_VERSION_%s\s+(\d+)" % name, text) for name in ("MAJOR", "MINOR", "PATCH")]
    return tuple(int(part.group(1)) for part in parts) if all(parts) else None


def path_problem(path):
    """Why ESP-IDF would dislike this folder, or None."""
    text = str(path)
    if " " in text:
        return "it contains a space"
    if not text.isascii():
        return "it contains an accented or non-English letter"
    odd = re.search(r"[&()'!;,%$#\[\]{}]", text)
    if odd:
        return "it contains the character %s" % odd.group(0)
    if WINDOWS and len(text) > 70:
        return "it is too long for Windows (%d characters)" % len(text)
    return None


def project_path_problem():
    """Like path_problem, for the project folder. Outside Windows these names build fine."""
    return path_problem(PROJECT) if WINDOWS else None


def work_root():
    """A folder that is safe for ESP-IDF on this computer."""
    if WINDOWS:
        return Path(os.environ.get("SystemDrive", "C:") + "\\esp")
    root = Path.home() / "esp"
    return Path("/opt/esp") if path_problem(root) else root


def default_tools_path():
    chosen = os.environ.get("IDF_TOOLS_PATH")
    path = Path(chosen) if chosen else Path.home() / ".espressif"
    return work_root() / "tools" if path_problem(path) else path


def find_idfs():
    candidates = []

    def add(path, tools=None, python=None):
        if path:
            candidates.append((Path(path), tools, python))

    home = Path.home()
    # Installed by Espressif's installation manager (EIM)
    for folder in (home / ".espressif" / "tools", Path("C:/Espressif/tools"), home / ".espressif"):
        try:
            data = json.loads((folder / "eim_idf.json").read_text(encoding="utf-8-sig"))
            for item in data.get("idfInstalled") or []:
                add(item.get("path"), item.get("idfToolsPath"), item.get("python"))
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    # Installed by older VS Code extensions
    for folder in (home / ".espressif", Path("C:/Espressif")):
        try:
            data = json.loads((folder / "esp_idf.json").read_text(encoding="utf-8-sig"))
            for item in (data.get("idfInstalled") or {}).values():
                add(item.get("path"), folder, item.get("python"))
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    # Usual folders
    add(os.environ.get("IDF_PATH"))
    for root in {work_root(), home / "esp", home / ".espressif", Path("C:/Espressif/frameworks"), Path("C:/esp")}:
        for pattern in ("esp-idf*", "v*/esp-idf"):
            try:
                for path in sorted(root.glob(pattern)):
                    add(path)
            except OSError:
                pass

    found, seen = [], set()
    for path, tools, python in candidates:
        key = os.path.normcase(os.path.realpath(str(path)))
        if key in seen or not (path / "tools/idf.py").is_file():
            continue
        seen.add(key)
        if python and not Path(python).is_file():
            python = None
        found.append(Idf(path, tools, python))
    return found


def idf_complete(idf):
    """False when a download was interrupted and submodules are missing."""
    needed = ("components/mbedtls/mbedtls/CMakeLists.txt", "components/esptool_py/project_include.cmake",
              "components/lwip/lwip/src/include/lwip/opt.h")
    return all((idf.path / item).is_file() for item in needed)


def activate(idf, quiet=True):
    """Builds idf.env, the environment ESP-IDF needs. Returns True when it works."""
    env = clean_env()
    env["IDF_PATH"] = str(idf.path)
    env["IDF_TOOLS_PATH"] = str(idf.tools or default_tools_path())
    python = idf.python or Path(sys.executable)
    if idf.python:
        env["IDF_PYTHON_ENV_PATH"] = str(idf.python.parent.parent)
    code, output = run([python, idf.path / "tools/idf_tools.py", "export", "--format", "key-value"], env, show=not quiet)
    if code:
        return False
    old_path = env.get("PATH", "")
    for line in output.splitlines():
        match = re.match(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match:
            value = match.group(2)
            if match.group(1) == "PATH":
                value = re.sub(r"%PATH%|\$PATH", lambda _: old_path, value)
            env[match.group(1)] = value
    env_dir = env.get("IDF_PYTHON_ENV_PATH")
    if not env_dir:
        return False
    env_python = Path(env_dir) / ("Scripts/python.exe" if WINDOWS else "bin/python")
    code, output = run([env_python, idf.path / "tools/idf.py", "--version"], env, show=False)
    if code or "ESP-IDF" not in output:
        return False
    if not (shutil.which("cmake", path=env["PATH"]) and shutil.which("ninja", path=env["PATH"])):
        return False
    idf.python, idf.env = env_python, env
    return True


def install_tools(idf):
    """Installs compilers and ESP-IDF's own Python setup."""
    say("Installing the compiler and tools. This is a large download, so it can take a while.")
    env = clean_env()
    env["IDF_PATH"] = str(idf.path)
    env["IDF_TOOLS_PATH"] = str(default_tools_path())
    tool = idf.path / "tools/idf_tools.py"
    wanted = ["required"]
    if not WINDOWS:
        wanted += [name for name in ("cmake", "ninja") if not shutil.which(name)]
    steps = [["install", "--targets=" + TARGET] + wanted, ["install-python-env"]]
    for step in steps:
        code, output = run([sys.executable, tool] + step, env)
        if code and step[0] == "install" and "IDF_GITHUB_ASSETS" not in env:
            say("That download failed. Trying Espressif's own server instead.")
            env["IDF_GITHUB_ASSETS"] = "dl.espressif.com/github_assets"
            code, output = run([sys.executable, tool] + step, env)
        if code:
            explain(output)
            raise Stop("The ESP-IDF tools could not be installed.")
    idf.tools, idf.python = default_tools_path(), None


def install_idf():
    if not shutil.which("git"):
        raise Stop("Git is missing. " + git_help())
    root = work_root()
    target = root / ("esp-idf-" + IDF_VERSION)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise Stop("The folder %s could not be created. Create it yourself, then run the wizard again." % root)
    if disk_free_gb(root) < FREE_GB_INSTALL:
        raise Stop("Installing ESP-IDF needs %d GB free on the drive with %s." % (FREE_GB_INSTALL, root))
    env = clean_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    git = ["git", "-c", "core.longpaths=true", "-c", "core.autocrlf=false"]
    if not (target / ".git").exists():
        if target.exists() and any(target.iterdir()):
            raise Stop("%s exists but is not an ESP-IDF download. Rename or delete it first." % target)
        say("Downloading ESP-IDF %s to %s" % (IDF_VERSION, target))
        code, output = run(git + ["clone", "--depth", "1", "--branch", IDF_VERSION,
                                  "https://github.com/espressif/esp-idf.git", target], env, cwd=root)
        if code:
            explain(output)
            raise Stop("ESP-IDF could not be downloaded.")
    idf = Idf(target)
    if not idf_complete(idf):
        say("Downloading the parts ESP-IDF depends on.")
        for attempt in range(3):
            code, output = run(git + ["submodule", "update", "--init", "--recursive", "--depth", "1"], env, cwd=target)
            if not code:
                break
            say("The download was interrupted. Trying again (%d of 3)." % (attempt + 1))
            time.sleep(3)
        if code:
            explain(output)
            raise Stop("ESP-IDF could not be downloaded completely. Run the wizard again to continue.")
        idf = Idf(target)
    if not idf.version:
        raise Stop("The ESP-IDF download in %s is damaged. Delete that folder and run the wizard again." % target)
    return idf


def get_idf(chip, allow_install=True):
    """Returns a working ESP-IDF for this chip."""
    title("ESP-IDF")
    found = find_idfs()
    good = [idf for idf in found if idf.suits(chip) and idf_complete(idf) and not path_problem(idf.path)]
    for idf in found:
        if idf in good:
            note("ok", "ESP-IDF %s in %s" % (idf.version_text, idf.path))
        elif idf.version and idf.version[:2] != IDF_SERIES:
            note("warn", "Skipping ESP-IDF %s in %s: this project needs 5.5.x." % (idf.version_text, idf.path))
        elif not idf.suits(chip):
            note("warn", "Skipping ESP-IDF %s in %s: your chip needs 5.5.3 or newer." % (idf.version_text, idf.path))
        else:
            note("warn", "Skipping ESP-IDF in %s: %s." % (
                idf.path, path_problem(idf.path) or "the download is incomplete"))
    good.sort(key=lambda idf: idf.version, reverse=True)
    for idf in good:
        if activate(idf):
            note("ok", "Using ESP-IDF %s" % idf.version_text)
            return idf
    if not allow_install:
        note("bad", "No working ESP-IDF 5.5.x was found.", "Choose \"Fix and build\" and the wizard installs it.")
        return None
    if good:
        idf = good[0]
        note("warn", "ESP-IDF %s is here, but its tools are missing or incomplete." % idf.version_text)
        if not confirm("Install the tools for ESP-IDF %s now?" % idf.version_text):
            raise Stop("Nothing was changed.")
    else:
        if not confirm("Install ESP-IDF %s into %s? It needs %d GB of free space. Other versions are left alone."
                       % (IDF_VERSION, work_root(), FREE_GB_INSTALL)):
            raise Stop("Nothing was installed.")
        idf = install_idf()
    install_tools(idf)
    if not activate(idf, quiet=False):
        raise Stop("ESP-IDF was installed but does not start.")
    note("ok", "ESP-IDF %s is ready" % idf.version_text)
    return idf


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def git_help():
    if WINDOWS:
        return "Install it from https://git-scm.com/download/win and run the wizard again."
    if MAC:
        return "Run: xcode-select --install   then run the wizard again."
    return "Install it with your package manager, for example: sudo apt install git"


def disk_free_gb(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(str(path)).free / 1e9


def missing_files():
    """Source files named in main/CMakeLists.txt that are missing or cut short."""
    main = PROJECT / "main"
    cmake = main / "CMakeLists.txt"
    if not cmake.is_file():
        return ["main/CMakeLists.txt"]
    names = re.findall(r'"([\w./-]+\.(?:c|cpp))"', cmake.read_text(encoding="utf-8", errors="replace"))
    missing = ["main/" + name for name in names if not (main / name).is_file()]
    for name in ("sdkconfig.defaults", "partitions.csv", "CMakeLists.txt", "components/bsp_extra/CMakeLists.txt",
                 "components/TinyGPSPlus-ESPIDF/TinyGPSPlus/src/TinyGPS++.cpp"):
        if not (PROJECT / name).is_file():
            missing.append(name)
    image = PROJECT / TACH_IMAGE
    if image.is_file() and tach_width() is None:
        missing.append(TACH_IMAGE + " (cut short)")
    return missing


def tach_width():
    try:
        with open(PROJECT / TACH_IMAGE, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 4000))
            match = re.search(rb"header\.w\s*=\s*(\d+)", handle.read())
    except OSError:
        return None
    return int(match.group(1)) if match else None


def is_stock_tach(data=None):
    """True for the 3.4 inch tach image that ships with the project."""
    if data is None:
        try:
            data = (PROJECT / TACH_IMAGE).read_bytes()
        except OSError:
            return False
    return hashlib.sha256(data.replace(b"\r", b"")).hexdigest() == STOCK_TACH


def stale_build():
    """Why the build folder cannot be reused, or None."""
    try:
        text = (PROJECT / "build/CMakeCache.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"^CMAKE_HOME_DIRECTORY:INTERNAL=(.*)$", text, re.M)
    if match and os.path.normcase(os.path.realpath(match.group(1))) != os.path.normcase(os.path.realpath(str(PROJECT))):
        return "it was made in another folder"
    match = re.search(r"^IDF_TARGET:\w+=(.*)$", text, re.M)
    if match and match.group(1) != TARGET:
        return "it was made for another chip"
    match = re.search(r"^CMAKE_C_COMPILER:\w+=(.*)$", text, re.M)
    if match and os.path.isabs(match.group(1)) and not os.path.exists(match.group(1)):
        return "its compiler is no longer on this computer"
    return None


def reachable(host):
    try:
        socket.create_connection((host, 443), timeout=6).close()
        return True
    except OSError:
        return False


def check_computer():
    """Reports on everything that commonly breaks. Returns False on a blocking problem."""
    title("Checking this computer")
    good = True
    note("ok", "%s %s, %s" % (platform.system(), platform.release(), platform.machine()))

    version = sys.version_info
    text = "Python %d.%d.%d" % version[:3]
    if version < (3, 9):
        note("bad", text + " is too old.", "Install Python 3.12 from https://www.python.org/downloads/")
        good = False
    elif sys.maxsize < 2 ** 32:
        note("bad", text + " is the 32-bit edition.", "Install the 64-bit edition of Python 3.12.")
        good = False
    elif version >= (3, 14):
        note("warn", text + " is very new. If installing the tools fails, install Python 3.12 as well.")
    else:
        note("ok", text)
    if not WINDOWS:
        try:
            import ensurepip  # noqa: F401
            import venv  # noqa: F401
        except ImportError:
            note("bad", "Python's venv module is missing.", "Run: sudo apt install python3-venv")
            good = False

    if shutil.which("git"):
        note("ok", "Git")
    else:
        note("bad", "Git is missing.", git_help())
        good = False

    problem = project_path_problem()
    if problem:
        note("warn", "The project folder can cause build errors because %s." % problem,
             "The wizard can copy the project to %s." % (work_root() / "center-cluster"))
    else:
        note("ok", "Project folder %s" % PROJECT)
    if "onedrive" in str(PROJECT).lower() or "Mobile Documents" in str(PROJECT):
        note("warn", "The project is in a cloud-synced folder, which can lock files during a build.")

    free = disk_free_gb(PROJECT)
    if free < FREE_GB_BUILD:
        note("bad", "Only %.1f GB free." % free, "Free up at least %d GB." % FREE_GB_BUILD)
        good = False
    else:
        note("ok", "%.0f GB free" % free)

    missing = missing_files()
    if missing:
        note("bad", "Project files are missing: " + ", ".join(missing[:4]) + (" ..." if len(missing) > 4 else ""),
             "Download the project again and extract the whole ZIP.")
        good = False
    else:
        note("ok", "All project files are present")

    reason = stale_build()
    if reason:
        note("warn", "The old build folder will be replaced: %s." % reason)

    blocked = [host for host in ("github.com", "dl.espressif.com", "components.espressif.com") if not reachable(host)]
    if blocked:
        note("warn", "Cannot reach %s." % ", ".join(blocked),
             "Downloads need these sites. Check the VPN, firewall or proxy.")
    else:
        note("ok", "Download servers are reachable")

    if not WINDOWS and not MAC:
        ports = [path for path in Path("/dev").glob("tty[AU][CS][MB]*")]
        if ports and not any(os.access(str(path), os.R_OK | os.W_OK) for path in ports):
            note("bad", "Your user may not use USB serial ports.",
                 "Run: sudo usermod -aG dialout $USER   then log out and back in.")
    return good


def offer_move():
    """Copies the project somewhere safe and restarts there when the path is a problem."""
    problem = project_path_problem()
    if not problem:
        return
    target = work_root() / "center-cluster"
    number = 2
    while target.exists():
        target = work_root() / ("center-cluster-%d" % number)
        number += 1
    if ASSUME_YES:
        return
    if not confirm("Copy the project to %s and continue there? The original stays as it is." % target):
        say("Continuing here. If the build fails, the folder name is the first thing to fix.")
        return
    try:
        shutil.copytree(str(PROJECT), str(target),
                        ignore=shutil.ignore_patterns("build", "managed_components", ".wizard-backup",
                                                      "venv", ".venv", "__pycache__", "node_modules"))
    except (OSError, shutil.Error) as error:
        raise Stop("The project could not be copied: %s" % error)
    say(paint("1", "From now on, use the project in %s" % target))
    sys.exit(subprocess.call([sys.executable, str(target / "scripts/setup_wizard.py"), "--build"] +
                             [item for item in sys.argv[1:] if item != "--build"], cwd=str(target)))


# ---------------------------------------------------------------------------
# Project settings
# ---------------------------------------------------------------------------
def set_options(text, options):
    """Changes CONFIG_ lines in sdkconfig text and leaves everything else alone."""
    newline = "\r\n" if "\r\n" in text else "\n"
    for name, value in options.items():
        line = "# CONFIG_%s is not set" % name if value == "n" else "CONFIG_%s=%s" % (name, value)
        pattern = re.compile(r"^(?:CONFIG_%s=[^\r\n]*|# CONFIG_%s is not set)(?=\r?$)" % (name, name), re.M)
        if pattern.search(text):
            text = pattern.sub(lambda _: line, text)
        else:
            text = text.rstrip("\r\n") + newline + line + newline
    return text


def option_on(name):
    for path in (PROJECT / "sdkconfig", PROJECT / "sdkconfig.defaults.esp32p4", PROJECT / "sdkconfig.defaults"):
        try:
            if re.search(r"^CONFIG_%s=y" % name, path.read_text(encoding="utf-8", errors="replace"), re.M):
                return True
            if path.name == "sdkconfig":
                return False
        except OSError:
            pass
    return False


def current_chip():
    if option_on("ESP32P4_REV_MIN_300"):
        return "v3.0"
    return "v3" if option_on("ESP32P4_REV_MIN_301") else "v1"


def current_screen():
    return "4" if option_on("BSP_LCD_TYPE_720_720_4_INCH") else "3.4"


def backup(path):
    BACKUP.mkdir(exist_ok=True)
    target = BACKUP / ("%s-%s" % (path.name, time.strftime("%Y%m%d-%H%M%S")))
    number = 2
    while target.exists():
        target = BACKUP / ("%s-%s-%d" % (path.name, time.strftime("%Y%m%d-%H%M%S"), number))
        number += 1
    return target


def write_text(path, text):
    with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as handle:
        handle.write(text)


def read_text(path):
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as handle:
        return handle.read()


def apply_settings(chip, screen):
    """Sets the project up for this board. Returns True when a clean build is needed."""
    options = dict(CHIP_SETTINGS[chip])
    options.update(SCREEN_SETTINGS[screen])
    rebuild = current_chip() != chip or current_screen() != screen
    # Local file that ESP-IDF adds to sdkconfig.defaults, so "Set target" keeps the choice too.
    local = PROJECT / "sdkconfig.defaults.esp32p4"
    text = "# Written by the setup wizard for this board. Not shared through git.\n"
    text += "".join("CONFIG_%s=%s\n" % item for item in options.items())
    if not local.is_file() or read_text(local) != text:
        write_text(local, text)
    config = PROJECT / "sdkconfig"
    if config.is_file():
        old = read_text(config)
        # ESP-IDF 5.5.1 and older drop options they do not know, so "n" and missing count as equal.
        differs = False
        for name, value in options.items():
            match = re.search(r"^CONFIG_%s=([^\r\n]*)" % name, old, re.M)
            now = match.group(1) if match else "n"
            if now != value:
                differs = True
                rebuild = rebuild or name == "PARTITION_TABLE_OFFSET"
        if differs:
            shutil.copy2(str(config), str(backup(config)))
            write_text(config, set_options(old, options))
    note("ok", "Project set for chip %s and the %s inch screen" % (CHIP_NAMES[chip], screen))
    return rebuild


def pin_board_package():
    """Older copies of the project ask for any version of the Waveshare package."""
    path = PROJECT / "components/bsp_extra/idf_component.yml"
    try:
        text = read_text(path)
    except OSError:
        return
    new = re.sub(r'(waveshare/esp32_p4_wifi6_touch_lcd_xc:\s*)["\']\*["\']', r'\1"0.0.1"', text)
    if new != text:
        write_text(path, new)
        note("ok", "Waveshare board package fixed at version 0.0.1")


def undo_idf6_workarounds():
    """Removes packages people added by hand to get ESP-IDF 6 going. They break 5.5 builds."""
    path = PROJECT / "main/idf_component.yml"
    try:
        text = read_text(path)
    except OSError:
        return
    extra = r"^[ \t]*espressif/(?:usb|esp_driver_\w+|esp_codec_dev|esp_lcd_touch)\s*:[ \t]*[\"'][^\r\n]*(?:\r?\n|$)"
    new = re.sub(extra, "", text, flags=re.M)
    if new != text:
        shutil.copy2(str(path), str(backup(path)))
        write_text(path, new)
        note("ok", "Removed packages that were added to main/idf_component.yml for ESP-IDF 6")


def install_tach_4in():
    """Uses the 4 inch tach image from the Downloads folder when it is there."""
    target = PROJECT / TACH_IMAGE
    for path in sorted((Path.home() / "Downloads").glob("ui_im*1656279599*.c"),
                       key=lambda item: item.stat().st_mtime, reverse=True):
        with open(path, "rb") as handle:
            data = handle.read()
        # The name inside the file has to match too: an early download had it wrong.
        if not is_stock_tach(data) and b"lv_img_dsc_t ui_img_1656279599 " in data[-4000:]:
            shutil.copy2(str(target), str(backup(target)))
            shutil.copyfile(str(path), str(target))
            note("ok", "Installed the 4 inch tach image from %s" % path)
            return


def check_tach_image(screen):
    if screen == "4" and is_stock_tach():
        note("warn", "The tach image is still the one for the 3.4 inch screen.",
             "Download the 4 inch image to your Downloads folder, then run the wizard again:")
        say("         " + TACH_4IN_URL)


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------
def list_ports(idf):
    script = ("import json\nfrom serial.tools import list_ports\n"
              "print('PORTS'+json.dumps([[p.device,p.description or '',p.vid or 0] for p in list_ports.comports()]))")
    _, output = run([idf.python, "-c", script], idf.env, show=False)
    match = re.search(r"^PORTS(\[.*\])$", output, re.M)
    ports = json.loads(match.group(1)) if match else []
    # Espressif, WCH, Silicon Labs, FTDI, Prolific: the USB chips found on ESP32 boards
    return [port for port in ports if port[2] in (0x303A, 0x1A86, 0x10C4, 0x0403, 0x067B)]


def parse_revision(text):
    """Chip family from esptool output or its revision error, or None."""
    match = re.search(r"this chip is revision v(\d+)\.(\d+)", text) or \
        re.search(r"ESP32-P4[^\n]*revision v(\d+)\.(\d+)", text)
    if not match:
        return None
    major, minor = int(match.group(1)), int(match.group(2))
    if major < 3:
        return "v1"
    return "v3.0" if (major, minor) == (3, 0) else "v3"


def read_board(idf, port=None):
    """Returns (port, chip). Either can be None."""
    ports = [[port, "", 0]] if port else list_ports(idf)
    last = ""
    for device, description, _ in ports:
        say("Looking at %s %s" % (device, description))
        _, output = run([idf.python, "-m", "esptool", "--port", device, "chip_id"], idf.env, show=False)
        chip = parse_revision(output)
        if chip:
            version = re.search(r"revision (v\d+\.\d+)", output)
            note("ok", "ESP32-P4 %s on %s" % (version.group(1) if version else "", device))
            return device, chip
        last = output
        other = re.search(r"Chip (?:is|type:)\s*(ESP32[\w-]*)", output)
        if other and "P4" not in other.group(1):
            say("  That is an %s, not the center display's ESP32-P4." % other.group(1))
            if other.group(1).startswith("ESP32-S3"):
                say("  The left and right gauges use that chip and have their own repositories.")
    if last:
        explain(last)
    return None, None


# ---------------------------------------------------------------------------
# Building, flashing and fixing
# ---------------------------------------------------------------------------
def diagnose(output):
    """First known problem in the output, or None."""
    # Compilers and esptool wrap lines, so match on text with single spaces as well.
    flat = re.sub(r"[ \t]+", " ", output)
    for problem in PROBLEMS:
        match = re.search(problem[1], flat, re.I)
        if match:
            start = flat.rfind("\n", 0, match.start()) + 1
            end = flat.find("\n", match.end())
            return problem, flat[start:end if end >= 0 else None].strip()[:300]
    return None


def explain(output):
    """Prints what went wrong in plain words. Returns the matching problem."""
    result = diagnose(output)
    say()
    if not result:
        say(paint("31", "The wizard does not know this error yet. The report has the details."))
        findings.append(("bad", "Unknown error"))
        return None
    problem, line = result
    say(paint("1;31", problem[2]))
    say("What to do: " + problem[3])
    say("Seen in the log: " + line)
    findings.append(("bad", "%s: %s" % (problem[0], line)))
    return problem


def remove_build():
    build = PROJECT / "build"
    if not build.exists():
        return
    # Only delete something that really is a build folder.
    if not (build / "CMakeCache.txt").is_file() and not (build / "CMakeFiles").is_dir() and any(build.iterdir()):
        build.rename(backup(build))
        return
    try:
        shutil.rmtree(str(build))
    except OSError:
        raise Stop("The build folder is in use. Close VS Code and any serial monitor, then run the wizard again.")


def refresh_packages():
    packages = PROJECT / "managed_components"
    if packages.exists():
        packages.rename(backup(packages))
    lock = PROJECT / "dependencies.lock"
    if lock.is_file():
        text = read_text(lock)
        match = re.search(r"waveshare/esp32_p4_wifi6_touch_lcd_xc:.*?\n    version: (\S+)", text, re.S)
        if match and match.group(1) != "0.0.1":
            lock.rename(backup(lock))
    pin_board_package()
    remove_build()


def idf_py(idf, *args):
    return run([idf.python, idf.path / "tools/idf.py"] + list(args), idf.env)


def build(idf, screen):
    """Builds, fixing known problems on the way. Returns True on success."""
    title("Building")
    say("The first build takes several minutes.")
    tried = set()
    low_memory = False
    while True:
        if low_memory:
            ninja = shutil.which("ninja", path=idf.env["PATH"]) or "ninja"
            code, output = run([ninja, "-C", PROJECT / "build", "-j", "2", "all"], idf.env)
        else:
            code, output = idf_py(idf, "build")
        if not code:
            say()
            say(paint("1;32", "The project was built successfully."))
            return True
        problem = explain(output)
        action = problem[4] if problem else None
        if problem and problem[0] == "your-code":
            errors = [line.strip() for line in re.findall(r"^.*[\\/]main[\\/].*error:.*$", output, re.M)]
            for line in list(dict.fromkeys(errors))[1:6]:  # the first one is already on screen
                say("  " + line)
        if not action or action in tried or action == "chip":
            return False
        tried.add(action)
        say(paint("1;33", "Fixing this and building again."))
        if action == "clean":
            remove_build()
        elif action == "packages":
            refresh_packages()
        elif action == "tools":
            install_tools(idf)
            if not activate(idf):
                return False
            remove_build()
        elif action == "manager":
            # Same major version, which is what ESP-IDF 5.5 asks for.
            code, output = run([idf.python, "-m", "pip", "install", "--upgrade",
                                "idf-component-manager>=2.4.11,<3"], idf.env)
            if code:
                explain(output)
                return False
            remove_build()
        elif action == "lowmem":
            low_memory = True


BOOT_WATCH = r"""
import sys, time, serial
port = serial.Serial()
port.port, port.baudrate, port.timeout = sys.argv[1], 115200, 0.2
port.dtr = False
port.rts = False
port.open()
port.rts = True
time.sleep(0.2)
port.rts = False
end, data = time.time() + 12, b""
while time.time() < end:
    try:
        data += port.read(4096)
    except serial.SerialException:
        # Built-in USB disappears for a moment whenever the chip restarts.
        try:
            port.close()
            time.sleep(0.5)
            port.open()
        except (serial.SerialException, OSError):
            pass
sys.stdout.buffer.write(data)
"""


def boot_problem(output):
    """What went wrong while starting up, or None."""
    if re.search(r"waiting for download", output, re.I):
        return ("The board is waiting for a download instead of starting.",
                "Unplug it, make sure BOOT is not pressed, and plug it back in.")
    crash = re.search(r"abort\(\) was called|Guru Meditation Error|assert failed|Stack smashing|"
                      r"Image requires chip rev|No bootable app|invalid header", output)
    if crash or len(re.findall(r"^.*rst:0x", output, re.M)) > 2:
        return ("The board keeps restarting, so the screen stays black.",
                "Post wizard-report.txt on Discord. It contains the startup messages that show why.")
    return None


def watch_boot(idf, port):
    """Reads the startup messages, because a build can flash fine and still crash."""
    say("Checking that the board starts. This takes about 12 seconds.")
    log_line("\nStartup messages:\n")
    code, output = run([idf.python, "-c", BOOT_WATCH, port], idf.env, show=False)
    if code or not output.strip():
        say("The board did not send startup messages on this port. Look at the screen to see if it works.")
        return True
    problem = boot_problem(output)
    if not problem:
        note("ok", "The board starts normally")
        return True
    say()
    say(paint("1;31", problem[0]))
    say("What to do: " + problem[1])
    findings.append(("bad", "Startup: " + problem[0]))
    return False


def flash(idf, port, screen):
    """Flashes, rebuilding once when the chip version turns out to be different."""
    for attempt in range(2):
        title("Flashing")
        args = (["-p", port] if port else []) + ["flash"]
        code, output = idf_py(idf, *args)
        if not code:
            say()
            say(paint("1;32", "The project is on the board."))
            return watch_boot(idf, port) if port else True
        problem = explain(output)
        chip = parse_revision(output)
        if not attempt and problem and problem[4] in ("clean", "packages", "tools"):
            say(paint("1;33", "Fixing this and building again."))
            refresh_packages() if problem[4] == "packages" else remove_build()
            if not build(idf, screen):
                return False
            continue
        if attempt or not problem or problem[4] != "chip" or not chip:
            return False
        if not idf.suits(chip):
            say("Your chip needs ESP-IDF 5.5.3 or newer. Run the wizard again and choose \"Fix and build\".")
            apply_settings(chip, screen)
            return False
        say(paint("1;33", "Your chip is %s. Changing the setting and building again." % CHIP_NAMES[chip]))
        apply_settings(chip, screen)
        remove_build()
        if not build(idf, screen):
            return False
    return False


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def hide_personal(text):
    home = str(Path.home())
    for name in {home, home.replace("\\", "/"), home.replace("\\", "\\\\")}:
        if len(name) > 3:
            text = re.sub(re.escape(name), "<home>", text, flags=re.I)
    text = re.sub(r"(?i)([\\/](?:users|home)[\\/])(?:[^\\/\r\n\"':]+(?=[\\/])|[^\\/\s\"':]+)", r"\1<user>", text)
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if len(user) > 3 and user.lower() not in ("root", "user", "admin"):
        text = re.sub(r"\b%s\b" % re.escape(user), "<user>", text, flags=re.I)
    return re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1", text)


def write_report():
    parts = ["Gauge cluster setup report", time.strftime("%Y-%m-%d %H:%M"),
             "System: %s" % platform.platform(), "Python: %s" % sys.version.split()[0],
             "Chip setting: %s" % current_chip(), "Screen setting: %s inch" % current_screen(),
             "Tach image width: %s" % tach_width()]
    parts += ["ESP-IDF: %s at %s" % (idf.version_text, idf.path) for idf in find_idfs()] or ["ESP-IDF: none found"]
    parts += ["", "What the wizard found:"]
    parts += ["  [%s] %s" % item for item in findings]
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    errors = [line for line in lines if re.search(r"error|fatal|failed", line, re.I)
              and not re.search(r"-W[\w-]*error|\.obj\b.*Building", line)]
    parts += ["", "Error lines:"] + ["  " + line[:400] for line in errors[-40:]]
    parts += ["", "End of the log:"] + ["  " + line[:400] for line in lines[-90:]]
    write_text(REPORT, hide_personal("\n".join(parts) + "\n"))
    say()
    say("Report saved: %s" % REPORT)
    say("If you need help, attach that file on Discord. Your user name has been removed from it.")


# ---------------------------------------------------------------------------
# Main steps
# ---------------------------------------------------------------------------
def fix_and_build(args, flash_after):
    if not check_computer():
        raise Stop("Fix the items marked FIX above, then run the wizard again.")
    offer_move()
    pin_board_package()
    undo_idf6_workarounds()

    # Any 5.5.x is enough to read the chip. A v3 chip may then need a newer one.
    chip = args.chip
    idf = get_idf(chip or "v1")
    title("Your board")
    port, detected = (None, None)
    if not args.no_board:
        while True:
            port, detected = read_board(idf, args.port)
            if detected or ASSUME_YES:
                break
            choice = ask("The board was not found. Plug it in with a USB-C data cable.",
                         [("retry", "I plugged it in, look again"), ("skip", "Continue without the board")], "retry")
            if choice == "skip":
                break
    if detected and chip and detected != chip:
        note("warn", "You asked for %s, but the board says %s. Using the board's answer."
             % (CHIP_NAMES[chip], CHIP_NAMES[detected]))
    chip = detected or chip
    if not chip:
        chip = ask("Which ESP32-P4 chip version is on your board?",
                   [("v1", "Older than v3.0, such as v1.3"), ("v3", "v3.1 or newer"),
                    ("keep", "Not sure, keep the current setting")], "keep")
        if chip == "keep":
            chip = current_chip()
    if not idf.suits(chip):
        idf = get_idf(chip)
    screen = args.screen or ask("Which screen do you have?",
                                [("3.4", "3.4 inch (800 x 800)"), ("4", "4 inch (720 x 720)"),
                                 ("other", "A different one")], current_screen())
    if screen == "other":
        note("warn", "This project only has drivers for Waveshare's round 3.4 and 4 inch ESP32-P4 screens.",
             "It may build and flash, but other screens stay black until their own drivers are added.")
        if not confirm("Build it anyway?", default=False):
            raise Stop("Start with the demo code from your screen's maker, then move the gauges over.")
        screen = current_screen()
    changed = apply_settings(chip, screen)
    if screen == "4" and is_stock_tach():
        install_tach_4in()
    check_tach_image(screen)
    reason = stale_build()
    if changed or reason:
        remove_build()
    if not build(idf, screen):
        return False
    if flash_after is None and port:
        flash_after = confirm("Flash the project to the board now?")
    elif flash_after is None:
        question = "Flash the project to the board now? Plug it in with a USB-C data cable first."
        while not port and ask(question, [("y", "It is plugged in, flash it"), ("n", "Not now")], "n") == "y":
            port, _ = read_board(idf, args.port)
            question = "The board was not found. Try another cable or USB port."
        flash_after = bool(port)
    if flash_after:
        return flash(idf, port or args.port, screen)
    say("To flash later, run the wizard again and choose \"Flash\".")
    say("To edit the code in VS Code, open exactly this folder: %s" % PROJECT)
    return True


def flash_only(args):
    idf = get_idf(args.chip or current_chip())
    title("Your board")
    port, chip = read_board(idf, args.port)
    if not port:
        raise Stop("No ESP32-P4 board was found. Plug it in with a USB-C data cable and try again.")
    screen = args.screen or current_screen()
    if chip != current_chip():
        say("The project is set for a different chip version, so it has to be built again.")
        if not idf.suits(chip):
            idf = get_idf(chip)
        apply_settings(chip, screen)
        remove_build()
        if not build(idf, screen):
            return False
    elif stale_build():
        remove_build()
        if not build(idf, screen):
            return False
    return flash(idf, port, screen)


def check_only(args):
    good = check_computer()
    idf = get_idf(args.chip or current_chip(), allow_install=False)
    if idf and not args.no_board:
        title("Your board")
        _, chip = read_board(idf, args.port)
        if not chip:
            note("warn", "No ESP32-P4 board was found over USB.")
        elif chip != current_chip():
            note("bad", "The project is set for chip %s, but yours is %s." % (
                CHIP_NAMES[current_chip()], CHIP_NAMES[chip]), "Choose \"Fix and build\".")
    check_tach_image(args.screen or current_screen())
    return good and idf is not None


def start_over(_args):
    if confirm("Delete the build folder and download the packages again? Your code and settings stay."):
        refresh_packages()
        say("Done. Choose \"Fix and build\" next.")
    return True


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Setup wizard for the ESP32-P4 gauge cluster")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build", action="store_true", help="fix and build without showing the menu")
    mode.add_argument("--check", action="store_true", help="look for problems and change nothing")
    mode.add_argument("--flash", action="store_true", help="flash the board, building first if needed")
    mode.add_argument("--clean", action="store_true", help="delete the build folder and downloaded packages")
    parser.add_argument("--yes", action="store_true", help="no questions, use default answers")
    parser.add_argument("--chip", choices=["v1", "v3.0", "v3"], help="v1: older than v3.0, v3: v3.1 or newer")
    parser.add_argument("--screen", choices=["3.4", "4"], help="screen size in inches")
    parser.add_argument("--port", help="USB port, for example COM5 or /dev/ttyACM0")
    parser.add_argument("--no-board", action="store_true", help="do not look for a board")
    return parser.parse_args(argv)


def main():
    global ASSUME_YES
    args = parse_args()
    ASSUME_YES = args.yes
    write_text(LOG, "")
    say(paint("1;36", "ESP32-P4 Gauge Cluster setup"))

    if args.check:
        job = "check"
    elif args.flash:
        job = "flash"
    elif args.clean:
        job = "clean"
    elif args.build or ASSUME_YES:
        job = "build"
    else:
        job = ask("What would you like to do?", [
            ("build", "Fix and build (start here)"), ("flash", "Flash the board"),
            ("check", "Only check for problems"), ("clean", "Start over with a clean build")], "build")

    good = False
    try:
        if job == "build":
            good = fix_and_build(args, False if ASSUME_YES else None)
        elif job == "flash":
            good = flash_only(args)
        elif job == "check":
            good = check_only(args)
        else:
            good = start_over(args)
    except Stop as stop:
        say()
        say(paint("1;31", str(stop)))
        findings.append(("bad", str(stop)))
    except KeyboardInterrupt:
        say("\nStopped. Run the wizard again to continue.")
        return 130
    except Exception as error:  # the report is most useful exactly when this happens
        import traceback
        log_line(traceback.format_exc())
        say(paint("1;31", "The wizard itself hit an error: %s" % error))
        findings.append(("bad", "Wizard error: %r" % error))
    if not good or job == "check":
        write_report()
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
