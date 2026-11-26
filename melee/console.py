"""The Console represents the engine running the game.

This can be Dolphin (Slippi's Ishiiruka) or an SLP file. The Console object
is your method to start and stop Dolphin, set configs, and get the latest GameState.
"""

from collections import defaultdict
import dataclasses
import enum
import json
from typing import Optional

import logging
import time
import os
import stat
import configparser
import csv
import subprocess
import platform
import math
import base64
import numpy as np
import shutil
import tempfile

from melee import enums
from melee.enums import Action
import melee.gamestate as gamestate_lib
from melee.gamestate import GameState, Projectile, PlayerState
from melee.slippstream import SlippstreamClient, EventType
from melee.slpfilestreamer import SLPFileStreamer
from melee import stages


# All Dolphin log type short names, from
# Source/Core/Common/Logging/LogManager.cpp (the first string of each m_log entry).
ALL_LOG_TYPES = [
    "Achievements", "ActionReplay", "Audio", "AI", "BOOT", "CP", "COMMON",
    "CONSOLE", "CI", "CORE", "DIO", "DSPHLE", "DSPLLE", "DSPMails", "DSP",
    "DVD", "JIT", "EXI", "FileMon", "FRAMEDUMP", "GDB_STUB", "GP", "Host GPU",
    "HSP", "IOS", "IOS_DI", "IOS_ES", "IOS_FS", "IOS_SD", "IOS_SSL", "IOS_STM",
    "IOS_NET", "IOS_USB", "IOS_WC24", "IOS_WFS", "IOS_WIIMOTE", "MASTER",
    "MemCard Manager", "MI", "NETPLAY", "HLE", "OSREPORT", "OSREPORT_HLE",
    "PE", "PI", "PowerPC", "SI", "SLIPPI", "SLIPPI_ONLINE",
    "SLIPPI_RUST_DEPENDENCIES", "SLIPPI_RUST_ONLINE", "SLIPPI_RUST_JUKEBOX",
    "SP1", "SYMBOLS", "Video", "VI", "Wiimote", "WII_IPC",
]

class SlippiVersionTooLow(Exception):
    """Raised when the Slippi version is not recent enough"""
    def __init__(self, message):
        self.message = message

class InvalidDolphinPath(Exception):
    """Raised when given path to Dolphin is invalid"""
    def __init__(self, message):
        self.message = message

def _ignore_fifos(src, names):
    fifos = []
    for name in names:
        path = os.path.join(src, name)
        if stat.S_ISFIFO(os.stat(path).st_mode):
            fifos.append(name)
    return fifos

def _copytree_safe(src, dst):
    shutil.copytree(src, dst, ignore=_ignore_fifos)

@dataclasses.dataclass
class DolphinInfo:
    install_dir: str
    is_mainline: bool
    settings: dict
    home_path: str
    iso_path: Optional[str]

def slippi_launcher_path() -> str:

    os_name = platform.system()
    home = os.path.expanduser("~")

    if os_name == "Windows":
        return os.path.join(
            home, 'AppData', 'Roaming', 'Slippi Launcher')

    elif os_name == "Darwin":
        return os.path.join(
            home, 'Library', 'Application Support', 'Slippi Launcher')

    elif os_name == "Linux":
        return os.path.join(
            home, '.config', 'Slippi Launcher')
    else:
        raise NotImplementedError(f"Unsupported OS '{os_name}'")


def _is_mainline(path: str) -> bool:
    if 'netplay-beta' in path:
        return True
    if 'netplay' not in path:
        raise ValueError(f"Unknown path '{path}'")
    return False

def _default_home_path(path: str, is_mainline: bool) -> str:
    # TODO: this function hasn't been tested in a while, some locations have moved
    home = os.path.expanduser("~")

    if platform.system() == "Darwin":
        return os.path.join(
            home, "Library", "Application Support",
            "com.project-slippi.dolphin",
            "netplay-beta" if is_mainline else "netplay",
            "User"
        )
    elif platform.system() == "Linux":
        if is_mainline:
            return os.path.join(home, ".config", "slippi-dolphin", "netplay-beta")
        else:
            return os.path.join(home, ".config", "SlippiOnline")


    # Next check if the home path is in the same dir as the exe
    user_path = path + "/User/"
    if os.path.isdir(user_path):
        return user_path

    raise FileNotFoundError("Could not find dolphin home directory.")

def default_dolphin_info() -> DolphinInfo:
    slippi_launcher = slippi_launcher_path()

    # Read the settings file to determine which dolphin version to use
    settings_path = os.path.join(slippi_launcher, 'Settings')
    with open(settings_path, 'r', encoding='utf-8') as f:
        settings = json.load(f)
    # Note: some users might be missing this flag.
    is_mainline = settings["settings"].get("useNetplayBeta", False)

    path = os.path.join(slippi_launcher, "netplay-beta" if is_mainline else "netplay")
    if not os.path.isdir(path):
        raise FileNotFoundError("Could not find dolphin install directory.")

    logging.info(f'Found dolphin install dir at {path}')

    home_path = _default_home_path(path, is_mainline)

    iso_path = settings["settings"].get("isoPath", None)
    if iso_path is not None and not os.path.isfile(iso_path):
        logging.warning(f"Could not find ISO at {iso_path}")
        iso_path = None
    else:
        logging.info(f"Found ISO at {iso_path}")

    return DolphinInfo(
        install_dir=path,
        is_mainline=is_mainline,
        settings=settings,
        home_path=home_path,
        iso_path=iso_path,
    )

# For backwards compatibility.
def default_dolphin_install_path() -> tuple[str, bool]:
    info = default_dolphin_info()
    return info.install_dir, info.is_mainline


def read_byte(event_bytes: bytes, offset: int):
    return np.ndarray((1,), ">B", event_bytes, offset)[0]

def read_shift_jis(event_bytes: bytes, offset: int):
    end = offset
    while event_bytes[end] != 0:
        end += 1
    return event_bytes[offset:end].decode('shift-jis')

def get_exe_path(path: str) -> str:
    """Return the path to the dolphin executable"""
    if os.path.isfile(path):
        return path

    # If it isn't the path to the exe, it is the install path
    is_mainline = _is_mainline(path)

    if platform.system() == "Darwin":
        exe_path = os.path.join(
            path,
            'Slippi_Dolphin.app' if is_mainline else 'Slippi Dolphin.app',
            'Contents', 'MacOS',
            'Slippi_Dolphin' if is_mainline else 'Slippi Dolphin')

    elif platform.system() == "Windows":
        # TODO: verify the mainline name on Windows
        exe_name = "Slippi_Dolphin.exe" if is_mainline else "Slippi Dolphin.exe"
        exe_path = os.path.join(path, exe_name)

    elif platform.system() == "Linux":
        if is_mainline:
            exe_name = 'Slippi_Netplay_Mainline-x86_64.AppImage'
        else:
            exe_name = 'Slippi_Online-x86_64.AppImage'
        exe_path = os.path.join(path, exe_name)

    else:
        raise NotImplementedError(f"Unsupported OS '{platform.system()}'")

    if not os.path.isfile(exe_path):
        raise FileNotFoundError(f'Could not find dolphin executable at {exe_path}')

    logging.info(f'Found dolphin executable at {exe_path}')

    return exe_path

# TODO: custom mainline builds can have headless support -- we should include
# that in the version output and parse it in get_dolphin_version
class DolphinBuild(enum.Enum):
    NETPLAY = enum.auto()
    PLAYBACK = enum.auto()
    EXI_AI = enum.auto()


@dataclasses.dataclass
class DolphinVersion:
    mainline: bool
    version: str
    build: DolphinBuild

def get_dolphin_version(path: str) -> DolphinVersion:
    exe_path = get_exe_path(path)

    result = subprocess.run(
        [exe_path, '--version'],
        capture_output=True, text=True)

    if platform.system() == 'Windows':
        if result.returncode == 0:
            return DolphinVersion(
                mainline=True,
                # On Windows, mainline returns the correct version, but
                # somehow avoids getting output captured, probably because it
                # uses "WriteConsole"?
                version='unknown',
                build=DolphinBuild.NETPLAY,
            )

        # Ishiiruka gives returncode 2 ** 32 - 1 = 4294967295, but still uses stdout...
        assert result.returncode == 2 ** 32 - 1
        return DolphinVersion(
            mainline=False,
            version=result.stdout.strip(),
            build=DolphinBuild.NETPLAY,
        )

    elif platform.system() == 'Linux':
        # Mainline
        if result.returncode == 0:
            output = result.stdout.strip()
            assert 'mainline' in output
            build = DolphinBuild.EXI_AI if 'ExiAI' in output else DolphinBuild.NETPLAY
            return DolphinVersion(
                mainline=True,
                version=output,
                build=build,
            )

        # Ishiiruka
        if result.returncode == 255:
            # Odd that output is in stdout instead of stderr
            output = result.stdout.strip()
            return DolphinVersion(
                mainline=False,
                version=output,
                build=DolphinBuild.NETPLAY,
            )

        # ExiAI Ishiiruka
        if result.returncode == 1:
            output = result.stderr.strip()
            contents = output.split(' - ')
            if contents[0] != 'Faster Melee' or contents[2] != 'ExiAI':
                raise ValueError(f'Unexpected dolphin version {output}')

            # "Slippi (VERSION)"
            begin = contents[1].find('(') + 1
            end = contents[1].find(')')
            version = contents[1][begin:end]

            return DolphinVersion(
                mainline=False,
                version=version,
                build=DolphinBuild.EXI_AI,
            )

        raise RuntimeError(f'Unexpected return code {result.returncode} from dolphin')

    elif platform.system() == 'Darwin':
        output = result.stdout if result.returncode == 0 else result.stderr
        output = output.strip()

        mainline = 'mainline' in output
        return DolphinVersion(
            mainline=mainline,
            version=output,
            build=DolphinBuild.NETPLAY,
        )

    else:
        raise NotImplementedError(f"Unsupported OS '{platform.system()}'")


@dataclasses.dataclass
class DumpConfig:
    dump: bool = False
    format: Optional[str] = None
    codec: Optional[str] = None
    encoder: Optional[str] = None
    path: Optional[str] = None

    def update_gfx_ini(self, gfx_ini: configparser.ConfigParser):
        section = 'Settings'
        if not gfx_ini.has_section(section):
            gfx_ini.add_section(section)
        if self.format:
            gfx_ini.set(section, 'DumpFormat', self.format)
        if self.codec:
            gfx_ini.set(section, 'DumpCodec', self.codec)
        if self.encoder:
            gfx_ini.set(section, 'DumpEncoder', self.encoder)
        if self.path:
            gfx_ini.set(section, 'DumpPath', self.path)

        gfx_ini.set(section, 'BitrateKbps', "3000")
        gfx_ini.set(section, 'InternalResolutionFrameDumps', "True")

# pylint: disable=too-many-instance-attributes
class Console:
    """The console object that represents your Dolphin / Wii / SLP file
    """
    def __init__(self,
                 path: Optional[str] = None,
                 is_dolphin: bool = True,
                 is_remote: bool = False,
                 dolphin_home_path: Optional[str] = None,
                 tmp_home_directory: bool = True,
                 copy_home_directory: bool = False,
                 slippi_address: str = "127.0.0.1",
                 slippi_port: int = 51441,
                 online_delay: int = 0,
                 blocking_input: bool = False,
                 polling_mode: bool = False,
                 polling_timeout: float = 0,
                 skip_rollback_frames: bool = True,
                 allow_old_version: bool = False,
                 logger=None,
                 setup_gecko_codes: bool = True,
                 fullscreen: Optional[bool] = True,
                 gfx_backend: Optional[str] = None,
                 disable_audio: bool = False,
                 audio_backend: str = "",
                 overclock: Optional[float] = None,
                 emulation_speed: float = 1.0,
                 background_input: bool = True,
                 save_replays: Optional[bool] = True,
                 replay_dir: Optional[str] = None,
                 replay_monthly_folders: Optional[bool] = None,
                 user_json_path: Optional[str] = None,
                 log_level: int = 3,  # WARN, see Source/Core/Common/Logging/Log.h
                 log_types: list[str] = ['SLIPPI'],
                 infinite_time: bool = False,
                 instant_match_restart: bool = False,
                 use_exi_inputs: bool = False,
                 enable_ffw: bool = False,
                 dump_config: Optional[DumpConfig] = None,
                 debug: bool = False,
                ):
        """Create a Console object

        Args:
            path (str): Path to the directory where your dolphin executable is located.
            dolphin_home_path (str): Path to dolphin user directory. Optional.
            is_dolphin (bool): Is this console a dophin instance, or SLP file?
            is_remote (bool): Is this console a remote instance?
            tmp_home_directory (bool): Use a temporary directory for the dolphin User path
                This is useful so instances don't interfere with each other.
            copy_home_directory (bool): Copy an existing home directory on the system.
                Unset to get a fresh directory that doesn't depend on system state.
            slippi_address (str): IP address of the Dolphin / Wii to connect to.
            slippi_port (int): UDP port that slippi will listen on
            online_delay (int): How many frames of delay to apply in online matches
            blocking_input (bool): Should dolphin block waiting for bot input
                This is only really useful if you're doing ML training.
            polling_mode (bool): Polls input to console rather than blocking for it
                When set, step() will always return immediately, but may be None if no
                gamestate is available yet.
            polling_timeout (float): In polling_mode, how long to wait for.
            allow_old_version (bool): Allow SLP versions older than 3.0.0 (rollback era)
                Only enable if you know what you're doing. You probably don't want this.
                Gamestates will be missing key information, come in really late, or possibly not work at all
            logger (logger.Logger): Logger instance to use. None for no logger.
            setup_gecko_codes (bool): Overwrites the user's GALE01r2.ini with libmelee's
                custom gecko codes. Should be used with tmp_home_directory.
            fullscreen (bool): Run melee fullscreen. None keeps the home
                directory's setting, e.g. the user's with copy_home_directory.
            gfx_backend (str): Graphics backend; "" for dolphin's default. None
                keeps the home directory's setting.
            disable_audio (bool): Turn off sound.
            overclock (bool): Overclock the dolphin CPU. I haven't seen any benefit to
                this in my experiments.
            emulation_speed (float): Speed the game runs at. Set to 0 for unlimited speed.
                Only works with mainline dolphin, Ishiiruka ignores this option.
            background_input (bool): Allow input to dolphin when it is not the focused window.
            save_replays (bool): Save slippi replays. None keeps the home
                directory's setting, e.g. the user's with copy_home_directory.
            replay_dir (str): Directory to save replays to. Defaults to "~/Slippi".
            user_json_path (str): Path to custom user.json for netplay. Doesn't work on
                Mac as the path is hardcoded.
            log_level (int): Dolphin log level.
            log_types (list[str]): Dolphin log categories to enable, by short name
                (e.g. 'SLIPPI', 'NETPLAY'). Pass ['ALL'] to enable every log type.
            infinite_time (bool): Set the game to infinite time mode.
            instant_match_restart: (bool): Whether to instantly restart matches when they end.
                This will pick a random legal stage to restart to.
            use_exi_inputs (bool): Enable gecko code for exi dolphin inputs. This is
                necessary for fast-forward mode which ignores dolphin's normal polling.
                Must be used with a compatible Ishiiruka branch such as
                https://github.com/vladfi1/slippi-Ishiiruka/tree/exi-ai-rebase. Note that
                this will likely be incompatible with netplay.
            enable_ffw (bool): Enable fast-forward mode. Useful for bot training. Must
                have use_exi_inputs=True.
            dump_config (DumpConfig): Settings for video dumps.
        """
        self.logger = logger
        self.is_dolphin = is_dolphin
        self.path = path
        self.dolphin_home_path = dolphin_home_path
        self.temp_dir = None

        self.processingtime = 0
        self._frametimestamp = time.time()
        self.slippi_address = slippi_address
        """(str): IP address of the Dolphin / Wii to connect to."""
        self.slippi_port = slippi_port
        """(int): UDP port of slippi server. Default 51441"""
        self.eventsize = [0] * 0x100
        self.connected = False
        self.nick = ""
        """(str): The nickname the console has given itself."""
        self.version = ""
        """(str): The Slippi version of the console"""
        self.cursor = 0
        from melee.controller import Controller  # avoid circular import
        self.controllers: list[Controller] = []
        self._current_stage = enums.Stage.NO_STAGE
        self._frame = 0
        self._polling_mode = polling_mode
        self._polling_timeout = polling_timeout
        self.skip_rollback_frames = skip_rollback_frames
        self.slp_version_tuple: Optional[tuple[int, int, int]] = None
        """(str): The SLP version this stream/file currently is."""
        self._allow_old_version = allow_old_version
        self._use_manual_bookends = False
        self._costumes = {0:0, 1:0, 2:0, 3:0}
        self._cpu_level = {0:0, 1:0, 2:0, 3:0}
        self._team_id = {0:0, 1:0, 2:0, 3:0}
        self._is_teams = False
        self._display_names: dict[int, str] = {}
        self._connect_codes: dict[int, str] = {}

        # Stage-specific state tracking
        self._fod_platforms: Optional[gamestate_lib.FoDPlatforms] = None
        self._whispy: Optional[gamestate_lib.WhispyBlowDirection] = None
        self._stadium_transformation: Optional[gamestate_lib.StadiumTransformation] = None

        self.setup_gecko_codes = setup_gecko_codes
        self.online_delay = online_delay
        self.blocking_input = blocking_input
        self.fullscreen = fullscreen
        self.gfx_backend = gfx_backend
        self.disable_audio = disable_audio
        self.audio_backend = audio_backend
        self.overclock = overclock
        self.emulation_speed = emulation_speed
        self.background_input = background_input
        self.save_replays = save_replays
        self.replay_dir = replay_dir
        self.replay_monthly_folders = replay_monthly_folders
        self.user_json_path = user_json_path
        self.log_level = log_level
        self.log_types = log_types
        self.infinite_time = infinite_time
        self.instant_match_restart = instant_match_restart
        self.use_exi_inputs = use_exi_inputs
        if enable_ffw and not use_exi_inputs:
            raise ValueError("Must use exi inputs to enable ffw mode.")
        self.enable_ffw = enable_ffw
        self.dump_config = dump_config
        self.debug = debug

        # Keep a running copy of the last gamestate produced
        self._prev_gamestate = GameState()
        # Half-completed gamestate not yet ready to add to the list
        self._temp_gamestate = None
        self._process = None

        if self.is_dolphin:
            self._slippstream = SlippstreamClient(self.slippi_address, self.slippi_port)

            if is_remote:
                if path:
                    raise ValueError("path specified for remote connection")
            else:
                path_given = self.path is not None

                self.dolphin_info: Optional[DolphinInfo] = None
                if self.path is None:
                    self.dolphin_info = default_dolphin_info()
                    self.path = self.dolphin_info.install_dir
                    self.is_mainline = self.dolphin_info.is_mainline
                    if self.dolphin_home_path is None:
                        self.dolphin_home_path = self.dolphin_info.home_path
                    logging.info('Using automatically detected dolphin install at ' + self.path)

                self.exe_path = get_exe_path(self.path)
                self.dolphin_version = get_dolphin_version(self.exe_path)

                if not path_given and self.dolphin_version.mainline != self.is_mainline:
                    raise RuntimeError(f"Detected dolphin version does not match expected version")
                else:
                    self.is_mainline = self.dolphin_version.mainline

                if tmp_home_directory:
                    self.temp_dir = tempfile.mkdtemp(prefix='libmelee_')
                    home_dir = os.path.join(self.temp_dir, "User")
                    if copy_home_directory:
                        _copytree_safe(self._get_dolphin_home_path(), home_dir)
                    self.dolphin_home_path = home_dir

                if gfx_backend == 'Null':
                    if not (self.is_mainline or self.dolphin_version.build == DolphinBuild.EXI_AI):
                        raise ValueError('Null video requires mainline or ExiAI Ishiiruka.')

                if self.dolphin_version.build is DolphinBuild.EXI_AI:
                    if not gfx_backend:
                        self.gfx_backend = 'Null'
                        logging.info('ExiAI dolphin detected, setting Null video backend.')
                        # TODO: modify ExiAI dolphin to use Null by default
                    elif gfx_backend != 'Null':
                        # In principle ExiAI could support something like EGL...
                        raise ValueError('ExiAI dolphin requires Null video backend.')

                if self.use_exi_inputs and self.dolphin_version.build != DolphinBuild.EXI_AI:
                    raise ValueError(
                        'EXI inputs require a custom dolphin build. '
                        'See https://github.com/vladfi1/libmelee?tab=readme-ov-file#setup-instructions')

                self._setup_home_directory()
        else:
            self._slippstream = SLPFileStreamer(self.path)

        # Prepare some structures for fixing melee data
        path = os.path.dirname(os.path.realpath(__file__))
        with open(path + "/actiondata.csv") as csvfile:
            #A list of dicts containing the frame data
            actiondata = list(csv.DictReader(csvfile))
            #Dict of sets
            self.zero_indices = defaultdict(set)
            for line in actiondata:
                if line["zeroindex"] == "True":
                    self.zero_indices[int(line["character"])].add(int(line["action"]))

        # Read the character data csv
        self.characterdata = dict()
        with open(path + "/characterdata.csv") as csvfile:
            reader = csv.DictReader(csvfile)
            for line in reader:
                del line["Character"]
                #Convert all fields to numbers
                for key, value in line.items():
                    line[key] = float(value)
                self.characterdata[enums.Character(line["CharacterIndex"])] = line

    def connect(self):
        """ Connects to the Slippi server (dolphin or wii).

        Returns:
            True is successful, False otherwise
        """
        connected = self._slippstream.connect()

        if not connected and self._process is not None:
            if self._process.poll() is not None:
                logging.error(f'Dolphin process terminated with code {self._process.returncode}')

        return connected

    def _get_dolphin_home_path(self):
        """Return the path to dolphin's home directory"""
        if self.dolphin_home_path:
            return self.dolphin_home_path

        assert self.path, "Must specify a dolphin path."
        # TODO: this method doesn't work if self.path points the executable
        return _default_home_path(self.path, self.is_mainline)

    def _get_dolphin_config_path(self):
        """ Return the path to dolphin's config directory."""
        return os.path.join(self._get_dolphin_home_path(), "Config")

    def get_dolphin_pipes_path(self, port):
        """Get the path of the named pipe input file for the given controller port
        """
        if platform.system() == "Windows":
            return '\\\\.\\pipe\\slippibot' + str(port)
        pipes_path = self._get_dolphin_home_path() + "/Pipes/"
        if not os.path.isdir(pipes_path):
            os.makedirs(pipes_path, exist_ok=True)
        return pipes_path + f"slippibot{port}"

    def run(self,
            iso_path: Optional[str] = None,
            dolphin_user_path: Optional[str] = None,
            environment_vars: Optional[dict] = None,
            platform: Optional[str] = None,
            ):
        """Run the Dolphin emulator.

        This starts the Dolphin process, so don't run this if you're connecting to an
        already running Dolphin instance.

        Args:
            iso_path (str, optional): Path to Melee ISO for dolphin to read
            dolphin_user_path (str, optional): Alternative user path for dolphin
                if not using the default
            environment_vars (dict, optional): Dict (string->string) of environment variables to set
            exe_name (str, optional): Name of the dolphin executable.
            platform (str, optional): Set to "headless" to run dolphin in
              headless mode. Default is typically gui, depending on how
              dolphin was built. Only applies to mainline dolphin; Ishiiruka
              bakes the platform into the executable at compilation time.
        """
        assert self.is_dolphin and self.path

        command = [self.exe_path]

        if iso_path is None and self.dolphin_info:
            iso_path = self.dolphin_info.iso_path

        if iso_path is not None:
            command.append("-e")
            command.append(iso_path)
        else:
            logging.warning('No ISO provided or found')

        dolphin_user_path = dolphin_user_path or self._get_dolphin_home_path()
        command.append("-u")
        command.append(dolphin_user_path)

        if platform is not None:
            if not self.is_mainline:
                raise ValueError('Can only set platform for mainline dolphin.')
            command.append("--platform")
            command.append(platform)

        env = os.environ.copy()
        if environment_vars is not None:
            env.update(environment_vars)

        logging.info(f'Running dolphin: "{" ".join(command)}"')
        self._process = subprocess.Popen(command, env=env)

    def interrupt(self):
        """Makes a step() that is waiting on dolphin raise EnetDisconnected.

        Thread-safe, so another thread can end a step() that would otherwise
        wait forever, e.g. when dolphin's emulation was stopped but its window
        is still open, so the connection stays up without sending frames.
        Takes up to a second. Call stop() afterwards as usual.
        """
        if isinstance(self._slippstream, SlippstreamClient):
            self._slippstream.interrupt()

    def stop(self):
        """ Stop the console.

        For Dolphin instances, this will kill the dolphin process.
        For Wiis and SLP files, it just shuts down our connection
         """
        if self.path:
            self.connected = False
            self._slippstream.shutdown()
            # If dolphin, kill the process
            if self._process is not None:
                # Sadly dolphin doesn't respect terminate
                self._process.kill()
                self._process.wait()
                self._process = None

        if self.temp_dir:
            shutil.rmtree(self.temp_dir)
            self.temp_dir = None

    def _setup_home_directory(self):
        self._setup_dolphin_ini()

        home_path = self._get_dolphin_home_path()
        slippi_path = os.path.join(home_path, 'Slippi')
        os.makedirs(slippi_path, exist_ok=True)
        user_json_path = os.path.join(slippi_path, 'user.json')

        self.has_user_json = False
        if self.user_json_path:
            shutil.copyfile(self.user_json_path, user_json_path)
            self.has_user_json = True
        elif os.path.exists(user_json_path):
            self.has_user_json = True
        elif not os.path.exists(user_json_path) and self.dolphin_info:
            src_path = os.path.join(self.dolphin_info.home_path, 'Slippi', 'user.json')
            if os.path.isfile(src_path):
                shutil.copyfile(src_path, user_json_path)
                self.has_user_json = True

        if self.setup_gecko_codes:
            self._setup_gecko_codes()

    def _setup_dolphin_ini(self):
        # Setup some dolphin config options
        config_path = self._get_dolphin_config_path()
        os.makedirs(config_path, exist_ok=True)
        dolphin_ini_path = os.path.join(config_path, "Dolphin.ini")

        config = configparser.ConfigParser()
        if os.path.isfile(dolphin_ini_path):
            config.read(dolphin_ini_path)

        for section in ["Core", "Input", "Display", "DSP", "Slippi", "Movie"]:
            if not config.has_section(section):
                config.add_section(section)

        if self.is_mainline:
          config.set("Slippi", 'EnableSpectator', "True")
          config.set("Slippi", 'SpectatorLocalPort', str(self.slippi_port))
          config.set("Slippi", 'OnlineDelay', str(self.online_delay))
          config.set("Slippi", 'BlockingPipes', str(self.blocking_input))

          if self.save_replays is not None:
              config.set("Slippi", "SaveReplays", str(self.save_replays))
          if self.replay_dir:
              config.set("Slippi", "ReplayDir", self.replay_dir)
          if self.replay_monthly_folders is not None:
              config.set("Slippi", "ReplayMonthlyFolders", str(self.replay_monthly_folders))
        else:
          config.set("Core", 'SlippiEnableSpectator', "True")
          config.set("Core", 'SlippiSpectatorLocalPort', str(self.slippi_port))
          config.set("Core", 'SlippiOnlineDelay', str(self.online_delay))
          config.set("Core", 'BlockingPipes', str(self.blocking_input))

          if self.save_replays is not None:
              config.set("Core", "SlippiSaveReplays", str(self.save_replays))
          if self.replay_dir:
              config.set("Core", "SlippiReplayDir", self.replay_dir)
          if self.replay_monthly_folders is not None:
              config.set("Core", "SlippiReplayMonthlyFolders", str(self.replay_monthly_folders))

        # None keeps the existing (e.g. copied) setting.
        if self.gfx_backend is not None:
            config.set("Core", "GFXBackend", self.gfx_backend)
        if self.fullscreen is not None:
            config.set("Display", "Fullscreen", str(self.fullscreen))

        config.set("Input", 'backgroundinput', str(self.background_input))

        if self.disable_audio:
            disable_str = "No Audio Output" if self.is_mainline else "No audio output"
            config.set("DSP", "Backend", disable_str)
        elif self.audio_backend:
            config.set("DSP", "Backend", self.audio_backend)

        if self.overclock:
            config.set("Core", "Overclock", str(self.overclock))
            config.set("Core", "OverclockEnable", "True")

        config.set("Core", "EmulationSpeed", str(self.emulation_speed))

        if self.dump_config:
            config.set("Movie", 'DumpFrames', str(self.dump_config.dump))

        with open(dolphin_ini_path, 'w') as dolphinfile:
            config.write(dolphinfile)

        # Set up logger config
        logger_ini_path = os.path.join(config_path, "Logger.ini")
        logger_config = configparser.ConfigParser()
        if os.path.isfile(logger_ini_path):
            logger_config.read(logger_ini_path)

        for section in ['Options', 'Logs']:
            if not logger_config.has_section(section):
                logger_config.add_section(section)

        logger_config.set("Options", "WriteToFile", "True")
        logger_config.set("Options", "Verbosity", str(self.log_level))

        log_types = ALL_LOG_TYPES if 'ALL' in self.log_types else self.log_types
        for log_type in log_types:
            logger_config.set("Logs", log_type, "True")

        with open(logger_ini_path, 'w') as f:
            logger_config.write(f)

        # Set up graphics config
        gfx_ini_path = os.path.join(config_path, "GFX.ini")

        gfx_config = configparser.ConfigParser()
        if os.path.isfile(gfx_ini_path):
            gfx_config.read(gfx_ini_path)

        if self.dump_config:
            self.dump_config.update_gfx_ini(gfx_config)

        with open(gfx_ini_path, 'w') as f:
            gfx_config.write(f)

    def _setup_gecko_codes(self):
        ini_name = "GALE01r2.ini"

        game_settings_path = os.path.join(self._get_dolphin_home_path(), 'GameSettings')
        os.makedirs(game_settings_path, exist_ok=True)
        dst_ini_path = os.path.join(game_settings_path, ini_name)

        libmelee_path = os.path.dirname(os.path.realpath(__file__))
        src_ini_path = os.path.join(libmelee_path, ini_name)
        with open(src_ini_path) as f:
            ini_text = f.read()

        extra_codes = []
        if self.infinite_time:
            extra_codes.append("$Optional: Infinite Time Mode")
        if self.instant_match_restart:
            extra_codes.append("$Optional: Instant Match")
        if self.use_exi_inputs:
            extra_codes.append("$Optional: Allow Bot Input Overrides")
        if self.enable_ffw:
            extra_codes.append("$Optional: FFW VS Mode")

        extra_codes = "\n".join(extra_codes)
        ini_text = ini_text.format(extra_codes=extra_codes)

        with open(dst_ini_path, "w") as f:
            f.write(ini_text)

    def setup_dolphin_controller(self, port, controllertype=enums.ControllerType.STANDARD):
        """Setup the necessary files for dolphin to recognize the player at the given
        controller port and type"""

        pipes_path = self.get_dolphin_pipes_path(port)
        if platform.system() != "Windows" and controllertype == enums.ControllerType.STANDARD:
            if not os.path.exists(pipes_path):
                os.mkfifo(pipes_path)

        #Read in dolphin's controller config file
        controller_config_path = os.path.join(self._get_dolphin_config_path(), "GCPadNew.ini")
        config = configparser.ConfigParser()
        config.read(controller_config_path)

        #Add a bot standard controller config to the given port
        section = "GCPad" + str(port)
        # Start from an empty section: settings left from a copied home
        # directory, e.g. a keyboard's stick calibration, distort the bot's inputs.
        config.remove_section(section)
        config.add_section(section)

        if controllertype == enums.ControllerType.STANDARD:
            config.set(section, 'Device', 'Pipe/0/slippibot' + str(port))
            config.set(section, 'Buttons/A', 'Button A')
            config.set(section, 'Buttons/B', 'Button B')
            config.set(section, 'Buttons/X', 'Button X')
            config.set(section, 'Buttons/Y', 'Button Y')
            config.set(section, 'Buttons/Z', 'Button Z')
            config.set(section, 'Buttons/L', 'Button L')
            config.set(section, 'Buttons/R', 'Button R')
            config.set(section, 'Buttons/Threshold', '50')
            config.set(section, 'Main Stick/Up', 'Axis MAIN Y +')
            config.set(section, 'Main Stick/Down', 'Axis MAIN Y -')
            config.set(section, 'Main Stick/Left', 'Axis MAIN X -')
            config.set(section, 'Main Stick/Right', 'Axis MAIN X +')
            config.set(section, 'Triggers/L', 'Button L')
            config.set(section, 'Triggers/R', 'Button R')
            config.set(section, 'Main Stick/Radius', '100')
            config.set(section, 'D-Pad/Up', 'Button D_UP')
            config.set(section, 'D-Pad/Down', 'Button D_DOWN')
            config.set(section, 'D-Pad/Left', 'Button D_LEFT')
            config.set(section, 'D-Pad/Right', 'Button D_RIGHT')
            config.set(section, 'Buttons/Start', 'Button START')
            config.set(section, 'Buttons/A', 'Button A')
            config.set(section, 'C-Stick/Up', 'Axis C Y +')
            config.set(section, 'C-Stick/Down', 'Axis C Y -')
            config.set(section, 'C-Stick/Left', 'Axis C X -')
            config.set(section, 'C-Stick/Right', 'Axis C X +')
            config.set(section, 'C-Stick/Radius', '100')
            config.set(section, 'Triggers/L-Analog', 'Axis L +')
            config.set(section, 'Triggers/R-Analog', 'Axis R +')
            # Note: this actually applies to digital presses. If set to 100,
            # digital presses no longer work because the comparison is strict.
            config.set(section, 'Triggers/Threshold', '90')
        #This section is unused if it's not a standard input (I think...)
        else:
            config.set(section, 'Device', 'XInput2/0/Virtual core pointer')

        with open(controller_config_path, 'w') as configfile:
            config.write(configfile)

        dolphin_config_path = os.path.join(self._get_dolphin_config_path(), "Dolphin.ini")
        config = configparser.ConfigParser()
        config.read(dolphin_config_path)
        # Indexed at 0. "6" means standard controller, "12" means GCN Adapter
        #  The enum is scoped to the proper value, here
        config.set("Core", 'SIDevice'+str(port-1), controllertype.value)
        with open(dolphin_config_path, 'w') as dolphinfile:
            config.write(dolphinfile)

    def step(self) -> Optional[GameState]:
        """ 'step' to the next state of the game and flushes all controllers

        Returns:
            GameState object that represents new current state of the game.
        """
        self.processingtime = time.time() - self._frametimestamp

        # Flush the controllers
        for controller in self.controllers:
            controller.flush()

        if self._temp_gamestate is None:
            self._temp_gamestate = GameState()
            self._events_this_frame = []

        frame_ended = False
        while not frame_ended:
            message = self._slippstream.dispatch(
                self._polling_mode, timeout=self._polling_timeout)
            if message is None:
                return None

            if message["type"] == "connect_reply":
                self.connected = True
                self.nick = message["nick"]
                self.version = message["version"]
                self.cursor = message["cursor"]

            elif message["type"] == "game_event":
                if len(message["payload"]) > 0:
                    if self.is_dolphin:
                        frame_ended = self.__handle_slippstream_events(base64.b64decode(message["payload"]), self._temp_gamestate)
                    else:
                        frame_ended = self.__handle_slippstream_events(message["payload"], self._temp_gamestate)

            elif message["type"] == "menu_event":
                if len(message["payload"]) > 0:
                    self.__handle_slippstream_menu_event(base64.b64decode(message["payload"]), self._temp_gamestate)
                    frame_ended = True

            elif self._use_manual_bookends and message["type"] == "frame_end" and self._frame != -10000:
                frame_ended = True

        gamestate = self._temp_gamestate
        self._temp_gamestate = None

        self.__fixframeindexing(gamestate)
        self.__fixiasa(gamestate)

        # Copy stage-specific attributes into the gamestate
        # TODO: make copies to avoid accidental mutation
        if self._current_stage is enums.Stage.FOUNTAIN_OF_DREAMS:
            gamestate.fod_platforms = self._fod_platforms
        elif self._current_stage is enums.Stage.DREAMLAND:
            gamestate.whispy = self._whispy
        elif self._current_stage is enums.Stage.POKEMON_STADIUM:
            gamestate.stadium_transformation = self._stadium_transformation

        # Insert some metadata into the gamestate
        gamestate.playedOn = self._slippstream.playedOn
        gamestate.startAt = self._slippstream.timestamp
        gamestate.consoleNick = self._slippstream.consoleNick
        for i, names in self._slippstream.players.items():
            try:
                gamestate.players[int(i)+1].nickName = names["names"]["netplay"]
            except KeyError:
                pass
            try:
                gamestate.players[int(i)+1].connectCode = names["names"]["code"]
            except KeyError:
                pass

        for port, player in gamestate.players.items():
          i = port - 1
          if i in self._display_names:
            player.displayName = self._display_names[i]
          if i in self._connect_codes:
            player.connectCode = self._connect_codes[i]

        # Start the processing timer now that we're done reading messages
        self._frametimestamp = time.time()
        return gamestate

    def __handle_slippstream_events(self, event_bytes: bytes, gamestate: GameState):
        """ Handle a series of events, provided sequentially in a byte array """
        gamestate.menu_state = enums.Menu.IN_GAME
        while len(event_bytes) > 0:
            command_byte = event_bytes[0]

            try:
                event_type = EventType(command_byte)
            except ValueError:
                logging.error("Got unknown event type: %s", command_byte)
                if self.debug:
                    import ipdb; ipdb.set_trace()

                if command_byte >= len(self.eventsize):
                    raise ValueError("Command byte %s is invalid.", command_byte)

                event_bytes = event_bytes[self.eventsize[command_byte]:]
                continue

            if event_type == EventType.MENU_EVENT:
                # https://github.com/project-slippi/dolphin/issues/31
                logging.error("Got a menu event in the middle of a frame. Continuing anyway.")
                self.__handle_slippstream_menu_event(event_bytes, gamestate)
                return True

            if event_type == EventType.PAYLOADS:
                cursor = 0x2
                payload_size = event_bytes[1]
                num_commands = (payload_size - 1) // 3
                for i in range(0, num_commands):
                    command = np.ndarray((1,), ">B", event_bytes, cursor)[0]
                    command_len = np.ndarray((1,), ">H", event_bytes, cursor + 0x1)[0]
                    self.eventsize[command] = command_len+1
                    cursor += 3
                event_bytes = event_bytes[payload_size + 1:]
                continue

            event_size = self.eventsize[command_byte]
            if len(event_bytes) < event_size:
                logging.warning("Something went wrong unpacking events. Data is probably missing")
                return False

            self._events_this_frame.append(event_type)

            # Big switch over event_type

            if event_type == EventType.GAME_START:
                self.__game_start(gamestate, event_bytes)
                # The game needs to know what to press on the first frame of the game
                #   Just give it empty input. Characters are not actionable anyway.
                for controller in self.controllers:
                    controller.release_all()
                    controller.flush()

            elif event_type == EventType.GAME_END:
                return self._use_manual_bookends

            elif event_type == EventType.FRAME_START:
                pass

            elif event_type == EventType.PRE_FRAME:
                self.__pre_frame(gamestate, event_bytes)

            elif event_type == EventType.POST_FRAME:
                self.__post_frame(gamestate, event_bytes)

            elif event_type == EventType.GECKO_CODES:
                pass

            elif event_type == EventType.FRAME_BOOKEND:
                self.__frame_bookend(gamestate, event_bytes)

                # We always return on a frame bookend, but that might leave
                # some data unprocessed; what should we do in that case?
                if len(event_bytes) > event_size:
                    logging.warning("Unprocessed data left after frame bookend.")

                # If this is an old frame, then don't return it.
                if gamestate.frame <= self._frame and self.skip_rollback_frames:
                    # In blocking mode we still need to flush the controllers
                    # on rollback frames, otherwise the game will hang.
                    if self.blocking_input:
                        for controller in self.controllers:
                            controller.flush()

                    self._temp_gamestate = GameState()
                    self._events_this_frame = []
                    return False
                self._frame = gamestate.frame
                return True

            elif event_type == EventType.ITEM_UPDATE:
                self.__item_update(gamestate, event_bytes)

            elif event_type == EventType.FOD_INFO:
                self.__fod_platforms(gamestate, event_bytes)

            elif event_type == EventType.DL_INFO:
                self.__whispy_blow(gamestate, event_bytes)

            elif event_type == EventType.PS_INFO:
                self.__stadium_transformation(gamestate, event_bytes)

            else:
                logging.error("Got an unhandled event type: %s", event_type)
                return False

            event_bytes = event_bytes[event_size:]

        return False

    def __game_start(self, gamestate: GameState, event_bytes: bytes):
        del gamestate  # unused
        self._frame = -10000
        major = np.ndarray((1,), ">B", event_bytes, 0x1)[0]
        minor = np.ndarray((1,), ">B", event_bytes, 0x2)[0]
        version_num = np.ndarray((1,), ">B", event_bytes, 0x3)[0]
        self.slp_version = str(major) + "." + str(minor) + "." + str(version_num)
        self.slp_version_tuple = (major, minor, version_num)
        self._use_manual_bookends = self._allow_old_version and major < 3
        if major < 3 and not self._allow_old_version:
            raise SlippiVersionTooLow(self.slp_version)
        try:
            self._current_stage = enums.to_internal_stage(
                np.ndarray((1,), ">H", event_bytes, 0x13)[0])
        except ValueError:
            self._current_stage = enums.Stage.NO_STAGE

        if self.slp_version_tuple >= (3, 18, 0):
            if self._current_stage is enums.Stage.FOUNTAIN_OF_DREAMS:
                self._fod_platforms = gamestate_lib.FoDPlatforms()
            elif self._current_stage is enums.Stage.DREAMLAND:
                self._whispy = gamestate_lib.WhispyBlowDirection.NONE
            elif self._current_stage is enums.Stage.POKEMON_STADIUM:
                self._stadium_transformation = gamestate_lib.StadiumTransformation()

        self._is_teams = not (np.ndarray((1,), ">H", event_bytes, 0xD)[0] == 0)

        for i in range(4):
            self._costumes[i] = np.ndarray((1,), ">B", event_bytes, 0x68 + (0x24 * i))[0]

        for i in range(4):
            self._cpu_level[i] = np.ndarray((1,), ">B", event_bytes, 0x74 + (0x24 * i))[0]

        for i in range(4):
            self._team_id[i] = np.ndarray((1,), ">B", event_bytes, 0x6E + (0x24 * i))[0]

        for i in range(4):
            if np.ndarray((1,), ">B", event_bytes, 0x66 + (0x24 * i))[0] != 1:
                self._cpu_level[i] = 0

        if self.slp_version_tuple >= (2, 0, 0):
            self.is_frozen_ps = bool(np.ndarray((1,), ">B", event_bytes, 0x1A2)[0])

        if self.slp_version_tuple >= (3, 9, 0):
            shift_jis_hash = b'\x81\x94'.decode('shift-jis')

            for i in range(4):
                self._display_names[i] = read_shift_jis(event_bytes, 0x1A5 + 0x1F * i)

                connect_code = read_shift_jis(event_bytes, 0x221 + 0xA * i)
                self._connect_codes[i] = connect_code.replace(shift_jis_hash, '#')

    def __pre_frame(self, gamestate: GameState, event_bytes):
        gamestate.frame = np.ndarray((1,), ">i", event_bytes, 0x1)[0]

        # Grab the physical controller state and put that into the controller state
        controller_port = np.ndarray((1,), ">B", event_bytes, 0x5)[0] + 1

        if controller_port not in gamestate.players:
            gamestate.players[controller_port] = PlayerState()
        playerstate = gamestate.players[controller_port]

        # Is this Nana?
        if np.ndarray((1,), ">B", event_bytes, 0x6)[0] == 1:
            playerstate.nana = PlayerState()
            playerstate = playerstate.nana

        playerstate.costume = self._costumes[controller_port-1]
        playerstate.cpu_level = self._cpu_level[controller_port-1]
        playerstate.team_id = self._team_id[controller_port-1]

        controller_state = playerstate.controller_state

        main_x = (np.ndarray((1,), ">f", event_bytes, 0x19)[0] / 2) + 0.5
        main_y = (np.ndarray((1,), ">f", event_bytes, 0x1D)[0] / 2) + 0.5
        controller_state.main_stick = (main_x, main_y)

        c_x = (np.ndarray((1,), ">f", event_bytes, 0x21)[0] / 2) + 0.5
        c_y = (np.ndarray((1,), ">f", event_bytes, 0x25)[0] / 2) + 0.5
        controller_state.c_stick = (c_x, c_y)

        raw_main_x = 0  # Added in 1.2.0
        raw_main_y = 0  # Added in 3.15.0
        try:
            raw_main_x = int(np.ndarray((1,), ">b", event_bytes, 0x3B)[0])
        except TypeError:
            pass
        try:
            raw_main_y = int(np.ndarray((1,), ">b", event_bytes, 0x40)[0])
        except TypeError:
            pass
        controller_state.raw_main_stick = (raw_main_x, raw_main_y)

        # The game interprets both shoulders together, so the processed value will always be the same
        trigger = (np.ndarray((1,), ">f", event_bytes, 0x29)[0])
        controller_state.l_shoulder = trigger
        controller_state.r_shoulder = trigger

        def parse_button_bits(button: dict, bits: int) -> int:
            button[enums.Button.BUTTON_A] = bool(bits & 0x0100)
            button[enums.Button.BUTTON_B] = bool(bits & 0x0200)
            button[enums.Button.BUTTON_X] = bool(bits & 0x0400)
            button[enums.Button.BUTTON_Y] = bool(bits & 0x0800)
            button[enums.Button.BUTTON_START] = bool(bits & 0x1000)
            button[enums.Button.BUTTON_Z] = bool(bits & 0x0010)
            button[enums.Button.BUTTON_R] = bool(bits & 0x0020)
            button[enums.Button.BUTTON_L] = bool(bits & 0x0040)
            button[enums.Button.BUTTON_D_LEFT] = bool(bits & 0x0001)
            button[enums.Button.BUTTON_D_RIGHT] = bool(bits & 0x0002)
            button[enums.Button.BUTTON_D_DOWN] = bool(bits & 0x0004)
            button[enums.Button.BUTTON_D_UP] = bool(bits & 0x0008)

        # physical buttons
        parse_button_bits(
            controller_state.button,
            int(np.ndarray((1,), ">H", event_bytes, 0x31)[0]))

        # processed buttons
        button_bits = int(np.ndarray((1,), ">I", event_bytes, 0x2D)[0])
        parse_button_bits(controller_state.processed_button, button_bits)
        # there are a few more things in the processed buttons

        if self._use_manual_bookends:
            self._frame = gamestate.frame

    def __post_frame(self, gamestate: GameState, event_bytes):
        gamestate.stage = self._current_stage
        gamestate.is_teams = self._is_teams
        assert gamestate.frame == np.ndarray((1,), ">i", event_bytes, 0x1)[0]
        controller_port = np.ndarray((1,), ">B", event_bytes, 0x5)[0] + 1

        if controller_port not in gamestate.players:
            gamestate.players[controller_port] = PlayerState()
        playerstate = gamestate.players[controller_port]

        # Is this Nana?
        if np.ndarray((1,), ">B", event_bytes, 0x6)[0] == 1:
            playerstate.nana = PlayerState()
            playerstate = playerstate.nana

        playerstate.position.x = np.ndarray((1,), ">f", event_bytes, 0xa)[0]
        playerstate.position.y = np.ndarray((1,), ">f", event_bytes, 0xe)[0]

        playerstate.character = enums.Character(np.ndarray((1,), ">B", event_bytes, 0x7)[0])
        action_value = np.ndarray((1,), ">H", event_bytes, 0x8)[0]
        try:
            playerstate.action = enums.Action(action_value)
        except ValueError:
            playerstate.action = gamestate_lib.UnknownAnimation(action_value)

        # Melee stores this in a float for no good reason. So we have to convert
        playerstate.facing = np.ndarray((1,), ">f", event_bytes, 0x12)[0] > 0

        playerstate.percent = np.ndarray((1,), ">f", event_bytes, 0x16)[0]
        playerstate.shield_strength = np.ndarray((1,), ">f", event_bytes, 0x1A)[0]
        playerstate.stock = np.ndarray((1,), ">B", event_bytes, 0x21)[0]
        playerstate.action_frame = int(np.ndarray((1,), ">f", event_bytes, 0x22)[0])

        try:
            sb4 = int(np.ndarray((1,), ">B", event_bytes, 0x29)[0])
            playerstate.is_powershield = (sb4 & 0x20) == 0x20
        except TypeError:
            playerstate.is_powershield = False

        try:
            playerstate.hitstun_frames_left = int(np.ndarray((1,), ">f", event_bytes, 0x2B)[0])
        except TypeError:
            playerstate.hitstun_frames_left = 0
        except ValueError:
            playerstate.hitstun_frames_left = 0
        try:
            playerstate.on_ground = not bool(np.ndarray((1,), ">B", event_bytes, 0x2F)[0])
        except TypeError:
            playerstate.on_ground = True
        try:
            playerstate.jumps_left = np.ndarray((1,), ">B", event_bytes, 0x32)[0]
        except TypeError:
            playerstate.jumps_left = 1

        try:
            playerstate.invulnerable = int(np.ndarray((1,), ">B", event_bytes, 0x34)[0]) != 0
        except TypeError:
            playerstate.invulnerable = False

        try:
            playerstate.speed_air_x_self = np.ndarray((1,), ">f", event_bytes, 0x35)[0]
        except TypeError:
            playerstate.speed_air_x_self = 0

        try:
            playerstate.speed_y_self = np.ndarray((1,), ">f", event_bytes, 0x39)[0]
        except TypeError:
            playerstate.speed_y_self = 0

        try:
            playerstate.speed_x_attack = np.ndarray((1,), ">f", event_bytes, 0x3D)[0]
        except TypeError:
            playerstate.speed_x_attack = 0

        try:
            playerstate.speed_y_attack = np.ndarray((1,), ">f", event_bytes, 0x41)[0]
        except TypeError:
            playerstate.speed_y_attack = 0

        try:
            playerstate.speed_ground_x_self = np.ndarray((1,), ">f", event_bytes, 0x45)[0]
        except TypeError:
            playerstate.speed_ground_x_self = 0

        try:
            playerstate.hitlag_left = int(np.ndarray((1,), ">f", event_bytes, 0x49)[0])
        except TypeError:
            playerstate.hitlag_left = 0

        # The pre-warning occurs when we first start a dash dance.
        if controller_port in self._prev_gamestate.players:
            if playerstate.action == Action.DASHING and \
                    self._prev_gamestate.players[controller_port].action not in [Action.DASHING, Action.TURNING]:
                playerstate.moonwalkwarning = True

        # Take off the warning if the player does an action other than dashing
        if playerstate.action != Action.DASHING:
            playerstate.moonwalkwarning = False

        # "off_stage" helper
        try:
            if (abs(playerstate.position.x) > stages.EDGE_GROUND_POSITION[gamestate.stage] or \
                    playerstate.position.y < -6) and not playerstate.on_ground:
                playerstate.off_stage = True
            else:
                playerstate.off_stage = False
        except KeyError:
            playerstate.off_stage = False

        # ECB top edge, x
        ecb_top_x = 0
        ecb_top_y = 0
        try:
            ecb_top_x = np.ndarray((1,), ">f", event_bytes, 0x4D)[0]
        except TypeError:
            ecb_top_x = 0
        # ECB Top edge, y
        try:
            ecb_top_y = np.ndarray((1,), ">f", event_bytes, 0x51)[0]
        except TypeError:
            ecb_top_y = 0
        playerstate.ecb.top.x = ecb_top_x
        playerstate.ecb.top.y = ecb_top_y
        playerstate.ecb_top = (ecb_top_x, ecb_top_y)

        # ECB bottom edge, x coord
        ecb_bot_x = 0
        ecb_bot_y = 0
        try:
            ecb_bot_x = np.ndarray((1,), ">f", event_bytes, 0x55)[0]
        except TypeError:
            ecb_bot_x = 0
        # ECB Bottom edge, y coord
        try:
            ecb_bot_y = np.ndarray((1,), ">f", event_bytes, 0x59)[0]
        except TypeError:
            ecb_bot_y = 0
        playerstate.ecb.bottom.x = ecb_bot_x
        playerstate.ecb.bottom.y = ecb_bot_y
        playerstate.ecb_bottom = (ecb_bot_x, ecb_bot_y)

        # ECB left edge, x coord
        ecb_left_x = 0
        ecb_left_y = 0
        try:
            ecb_left_x = np.ndarray((1,), ">f", event_bytes, 0x5D)[0]
        except TypeError:
            ecb_left_x = 0
        # ECB left edge, y coord
        try:
            ecb_left_y = np.ndarray((1,), ">f", event_bytes, 0x61)[0]
        except TypeError:
            ecb_left_y = 0
        playerstate.ecb.left.x = ecb_left_x
        playerstate.ecb.left.y = ecb_left_y
        playerstate.ecb_left = (ecb_left_x, ecb_left_y)

        # ECB right edge, x coord
        ecb_right_x = 0
        ecb_right_y = 0
        try:
            ecb_right_x = np.ndarray((1,), ">f", event_bytes, 0x65)[0]
        except TypeError:
            ecb_right_x = 0
        # ECB right edge, y coord
        try:
            ecb_right_y = np.ndarray((1,), ">f", event_bytes, 0x69)[0]
        except TypeError:
            ecb_right_y = 0
        playerstate.ecb.right.x = ecb_right_x
        playerstate.ecb.right.y = ecb_right_y
        playerstate.ecb_right = (ecb_right_x, ecb_right_y)
        if self._use_manual_bookends:
            self._frame = gamestate.frame

    def __frame_bookend(self, gamestate: GameState, event_bytes: bytes):
        self._prev_gamestate = gamestate
        # Calculate helper distance variable
        #   This is a bit kludgey.... :/
        i = 0
        player_one_x, player_one_y, player_two_x, player_two_y = 0, 0, 0, 0
        for _, player_state in gamestate.players.items():
            if i == 0:
                player_one_x, player_one_y = player_state.position.x, player_state.position.y
            if i == 1:
                player_two_x, player_two_y = player_state.position.x, player_state.position.y
            i += 1
        xdist = player_one_x - player_two_x
        ydist = player_one_y - player_two_y
        gamestate.distance = math.sqrt((xdist**2) + (ydist**2))

    def __item_update(self, gamestate: GameState, event_bytes: bytes):
        assert np.ndarray((1,), ">i", event_bytes, 0x1)[0] == gamestate.frame

        projectile = Projectile()
        projectile.position.x = np.ndarray((1,), ">f", event_bytes, 0x14)[0]
        projectile.position.y = np.ndarray((1,), ">f", event_bytes, 0x18)[0]
        projectile.speed.x = np.ndarray((1,), ">f", event_bytes, 0xc)[0]
        projectile.speed.y = np.ndarray((1,), ">f", event_bytes, 0x10)[0]

        raw_projectile_type = np.ndarray((1,), ">H", event_bytes, 0x5)[0]
        try:
            projectile.type = enums.ProjectileType(raw_projectile_type)
        except ValueError:
            projectile.type = gamestate_lib.UnknownProjectileType(raw_projectile_type)

        projectile.expiration_frames = int(np.ndarray((1,), ">f", event_bytes, 0x1E)[0])

        projectile.subtype = np.ndarray((1,), ">B", event_bytes, 0x7)[0]

        # # Ignore exploded Samus bombs. They are subtype 3
        # if projectile.type == enums.ProjectileType.SAMUS_BOMB and projectile.subtype == 3:
        #     return
        # # Ignore exploded Samus missles
        # if projectile.type == enums.ProjectileType.SAMUS_MISSLE and projectile.subtype in [2, 3]:
        #     return
        # # Ignore Samus charge beam while charging (not firing)
        # if projectile.type == enums.ProjectileType.SAMUS_CHARGE_BEAM and projectile.subtype == 0:
        #     return

        projectile.spawn_id = np.ndarray((1,), ">I", event_bytes, 0x22)[0]

        if self.slp_version_tuple >= (3, 6, 0):
            # 0-3 for the player that owns the item. -1 when not owned
            projectile.owner = np.ndarray((1,), ">b", event_bytes, 0x2A)[0] + 1

        if len(gamestate.projectiles) >= 15:
            logging.error("More than 15 projectiles. Something is probably wrong.")

        # Add the projectile to the gamestate list
        gamestate.projectiles.append(projectile)

    def __handle_slippstream_menu_event(self, event_bytes, gamestate: GameState):
        """ Internal handler for slippstream menu events

        Modifies specified gamestate based on the event bytes
         """
        scene = np.ndarray((1,), ">H", event_bytes, 0x1)[0]
        if scene == 0x02:
            gamestate.menu_state = enums.Menu.CHARACTER_SELECT
            # All the controller ports are active on this screen
            gamestate.players[1] = PlayerState()
            gamestate.players[2] = PlayerState()
            gamestate.players[3] = PlayerState()
            gamestate.players[4] = PlayerState()
        elif scene in [0x0102, 0x0108]:
            gamestate.menu_state = enums.Menu.STAGE_SELECT
            gamestate.players[1] = PlayerState()
            gamestate.players[2] = PlayerState()
            gamestate.players[3] = PlayerState()
            gamestate.players[4] = PlayerState()

        elif scene == 0x0202:
            gamestate.menu_state = enums.Menu.IN_GAME
        elif scene == 0x0001:
            gamestate.menu_state = enums.Menu.MAIN_MENU
        elif scene == 0x0008:
            gamestate.menu_state = enums.Menu.SLIPPI_ONLINE_CSS
            gamestate.players[1] = PlayerState()
            gamestate.players[2] = PlayerState()
            gamestate.players[3] = PlayerState()
            gamestate.players[4] = PlayerState()
        elif scene == 0x0000:
            gamestate.menu_state = enums.Menu.PRESS_START
        else:
            gamestate.menu_state = enums.Menu.UNKNOWN_MENU

        # controller port statuses at CSS
        if gamestate.menu_state in [enums.Menu.CHARACTER_SELECT, enums.Menu.SLIPPI_ONLINE_CSS]:
            gamestate.players[1].controller_status = enums.ControllerStatus(np.ndarray((1,), ">B", event_bytes, 0x25)[0])
            gamestate.players[2].controller_status = enums.ControllerStatus(np.ndarray((1,), ">B", event_bytes, 0x26)[0])
            gamestate.players[3].controller_status = enums.ControllerStatus(np.ndarray((1,), ">B", event_bytes, 0x27)[0])
            gamestate.players[4].controller_status = enums.ControllerStatus(np.ndarray((1,), ">B", event_bytes, 0x28)[0])

            # CSS Cursors
            gamestate.players[1].cursor.x = np.ndarray((1,), ">f", event_bytes, 0x3)[0]
            gamestate.players[1].cursor.y = np.ndarray((1,), ">f", event_bytes, 0x7)[0]
            gamestate.players[2].cursor.x = np.ndarray((1,), ">f", event_bytes, 0xB)[0]
            gamestate.players[2].cursor.y = np.ndarray((1,), ">f", event_bytes, 0xF)[0]
            gamestate.players[3].cursor.x = np.ndarray((1,), ">f", event_bytes, 0x13)[0]
            gamestate.players[3].cursor.y = np.ndarray((1,), ">f", event_bytes, 0x17)[0]
            gamestate.players[4].cursor.x = np.ndarray((1,), ">f", event_bytes, 0x1B)[0]
            gamestate.players[4].cursor.y = np.ndarray((1,), ">f", event_bytes, 0x1F)[0]

            # Ready to fight banner
            gamestate.ready_to_start = np.ndarray((1,), ">B", event_bytes, 0x23)[0]

            # Character selected
            try:
                gamestate.players[1].character = enums.to_internal(np.ndarray((1,), ">B", event_bytes, 0x29)[0])
                gamestate.players[1].character_selected = gamestate.players[1].character
            except TypeError:
                gamestate.players[1].character = enums.Character.UNKNOWN_CHARACTER
                gamestate.players[1].character_selected = enums.Character.UNKNOWN_CHARACTER
            try:
                gamestate.players[2].character = enums.to_internal(np.ndarray((1,), ">B", event_bytes, 0x2A)[0])
                gamestate.players[2].character_selected = gamestate.players[2].character
            except TypeError:
                gamestate.players[2].character = enums.Character.UNKNOWN_CHARACTER
                gamestate.players[2].character_selected = enums.Character.UNKNOWN_CHARACTER
            try:
                gamestate.players[3].character = enums.to_internal(np.ndarray((1,), ">B", event_bytes, 0x2B)[0])
                gamestate.players[3].character_selected = gamestate.players[3].character

            except TypeError:
                gamestate.players[3].character = enums.Character.UNKNOWN_CHARACTER
                gamestate.players[3].character_selected = enums.Character.UNKNOWN_CHARACTER
            try:
                gamestate.players[4].character = enums.to_internal(np.ndarray((1,), ">B", event_bytes, 0x2C)[0])
                gamestate.players[4].character_selected = gamestate.players[4].character
            except TypeError:
                gamestate.players[4].character = enums.Character.UNKNOWN_CHARACTER
                gamestate.players[4].character_selected = enums.Character.UNKNOWN_CHARACTER

            # Coin down
            try:
                gamestate.players[1].coin_down = np.ndarray((1,), ">B", event_bytes, 0x2D)[0] == 2
            except TypeError:
                gamestate.players[1].coin_down = False
            try:
                gamestate.players[2].coin_down = np.ndarray((1,), ">B", event_bytes, 0x2E)[0] == 2
            except TypeError:
                gamestate.players[2].coin_down = False
            try:
                gamestate.players[3].coin_down = np.ndarray((1,), ">B", event_bytes, 0x2F)[0] == 2
            except TypeError:
                gamestate.players[3].coin_down = False
            try:
                gamestate.players[4].coin_down = np.ndarray((1,), ">B", event_bytes, 0x30)[0] == 2
            except TypeError:
                gamestate.players[4].coin_down = False

        if gamestate.menu_state == enums.Menu.STAGE_SELECT:
            # Stage
            try:
                gamestate.stage = enums.Stage(np.ndarray((1,), ">B", event_bytes, 0x24)[0])
            except ValueError:
                gamestate.stage = enums.Stage.NO_STAGE

            # Stage Select Cursor X, Y
            stage_select_cursor_x = np.ndarray((1,), ">f", event_bytes, 0x31)[0]
            stage_select_cursor_y = np.ndarray((1,), ">f", event_bytes, 0x35)[0]

            for player in gamestate.players.values():
                player.cursor.x = stage_select_cursor_x
                player.cursor.y = stage_select_cursor_y

        # Frame count
        gamestate.frame = np.ndarray((1,), ">i", event_bytes, 0x39)[0]

        # Sub-menu
        try:
            gamestate.submenu = enums.SubMenu(np.ndarray((1,), ">B", event_bytes, 0x3D)[0])
        except TypeError:
            gamestate.submenu = enums.SubMenu.UNKNOWN_SUBMENU
        except ValueError:
            gamestate.submenu = enums.SubMenu.UNKNOWN_SUBMENU

        # Selected menu
        try:
            gamestate.menu_selection = np.ndarray((1,), ">B", event_bytes, 0x3E)[0]
        except TypeError:
            gamestate.menu_selection = 0

        # Online costume chosen
        try:
            if gamestate.menu_state == enums.Menu.SLIPPI_ONLINE_CSS:
                for i in range(4):
                    gamestate.players[i+1].costume = np.ndarray((1,), ">B", event_bytes, 0x3F)[0]
        except TypeError:
            pass

        # This value is 0x05 in the nametag entry
        try:
            if gamestate.menu_state == enums.Menu.SLIPPI_ONLINE_CSS:
                nametag = np.ndarray((1,), ">B", event_bytes, 0x40)[0]
                if nametag == 0x05:
                    gamestate.submenu = enums.SubMenu.NAME_ENTRY_SUBMENU
                elif nametag == 0x00:
                    gamestate.submenu = enums.SubMenu.ONLINE_CSS
        except TypeError:
            pass

        # CPU Level
        try:
            for i in range(4):
                gamestate.players[i+1].cpu_level = np.ndarray((1,), ">B", event_bytes, 0x41 + i)[0]
        except TypeError:
            pass
        except KeyError:
            pass

        # Is Holding CPU Slider
        try:
            for i in range(4):
                gamestate.players[i+1].is_holding_cpu_slider = np.ndarray((1,), ">B", event_bytes, 0x45 + i)[0]
        except TypeError:
            pass
        except KeyError:
            pass

        # Set CPU level to 0 if we're not a CPU
        for port in gamestate.players:
            if gamestate.players[port].controller_status != enums.ControllerStatus.CONTROLLER_CPU:
                gamestate.players[port].cpu_level = 0

    def __fod_platforms(self, gamestate: GameState, event_bytes: bytes):
        if self._fod_platforms is None:
            raise ValueError("Fountain of Dreams platforms not initialized")

        platform = np.ndarray((1,), ">B", event_bytes, 0x5)[0]
        height = np.ndarray((1,), ">f", event_bytes, 0x6)[0]

        if platform == 0:
            self._fod_platforms.right = height
        elif platform == 1:
            self._fod_platforms.left = height
        else:
            raise ValueError("Unknown FoD platform type: {}".format(platform))

    def __whispy_blow(self, gamestate: GameState, event_bytes: bytes):
        if self._whispy is None:
            raise ValueError("Whispy not initialized")

        direction = np.ndarray((1,), ">B", event_bytes, 0x5)[0]
        self._whispy = gamestate_lib.WhispyBlowDirection(direction)

    def __stadium_transformation(self, gamestate: GameState, event_bytes: bytes):
        if self._stadium_transformation is None:
            raise ValueError("Stadium transformations not initialized")

        # TODO: we always get a 1 at the start of a new transformation, which is
        # not a valid StadiumTransformationEvent. Figure out what that is.
        event = np.ndarray((1,), ">B", event_bytes, 0x5)[0]
        try:
            self._stadium_transformation.event = gamestate_lib.StadiumTransformationEvent(event)
        except ValueError:
            self._stadium_transformation.event = event

        self._stadium_transformation.type = gamestate_lib.StadiumTransformationType(
            np.ndarray((1,), ">H", event_bytes, 0x7)[0])

    def __fixframeindexing(self, gamestate: GameState):
        """ Melee's indexing of action frames is wildly inconsistent.
            Here we adjust all of the frames to be indexed at 1 (so math is easier)"""
        for _, player in gamestate.players.items():
            if player.action.value in self.zero_indices[player.character.value]:
                player.action_frame = player.action_frame + 1

    def __fixiasa(self, gamestate: GameState):
        """ The IASA flag doesn't set or reset for special attacks.
            So let's just set IASA to False for all non-A attacks.
        """
        for _, player in gamestate.players.items():
            # Luckily for us, all the A-attacks are in a contiguous place in the enums!
            #   So we don't need to call them out one by one
            if player.action.value < Action.NEUTRAL_ATTACK_1.value or player.action.value > Action.DAIR.value:
                player.iasa = False
