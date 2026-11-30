import shlex
import shutil
import stat
import subprocess
import os
import base64
import json
import ssl
import asyncio
import secrets
import time
import glob
import socket
import pwd
import re

from typing import Sequence
from urllib.error import URLError
from urllib.request import Request, HTTPError, HTTPRedirectHandler, build_opener, HTTPSHandler
from http.client import OK, UNAUTHORIZED
from enum import Enum
from dataclasses import dataclass

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class RequestError(Enum):
    UNAUTHORIZED = "unauthorized"
    UNREACHABLE = "unreachable"
    OTHER = "other"

@dataclass(frozen=True)
class RequestResult:
    ok: bool
    data: dict | None
    error: RequestError | None

    @classmethod
    def success(cls, data: dict) -> "RequestResult":
        return cls(ok=True, data=data, error=None)

    @classmethod
    def failure(cls, error: RequestError) -> "RequestResult":
        return cls(ok=False, data=None, error=error)

    def is_unauthorized(self) -> bool:
        return self.error == RequestError.UNAUTHORIZED

    def is_unreachable(self) -> bool:
        return self.error == RequestError.UNREACHABLE

class SunshineController:
    SunshineFlatpakAppId = "dev.lizardbyte.app.Sunshine"
    BwrapSourcePath = "/usr/bin/bwrap"
    MountsPath = "/proc/self/mounts"
    OsReleasePath = "/etc/os-release"
    # Sunshine runs as root, so its config lives in the root user's home
    SunshineConfigPath = "/root/.var/app/dev.lizardbyte.app.Sunshine/config/sunshine/sunshine.conf"
    WebUiPort = 47990
    # Seconds a PIN may take: Sunshine answers /api/pin only once the client
    # has finished pairing, after up to its ping_timeout (10 s by default)
    PairingTimeout = 30
    # The system installation, which is where Sunshine is installed
    FlatpakSystemPath = "/var/lib/flatpak"
    # How old flatpak lets a remote's appstream data get before a plain
    # 'flatpak update' refreshes it (FLATPAK_APPSTREAM_TTL)
    AppstreamMaxAge = 24 * 60 * 60
    logger = None

    authHeader = ""

    # Whether the socket-discovery fallback warning has already been logged;
    # kept as state so the retry loop in start_async does not repeat it every second
    _socket_fallback_warned = False

    def __init__(self, logger) -> None:
        """
        Initialize the SunshineController instance.
        """
        assert logger is not None
        self.logger = logger

        # Whether to force gamescope composition (vs direct scanout) while
        # streaming. Applied at the end of start_async and cleared in stop_async,
        # so every start/stop path is covered regardless of caller. Only takes
        # effect while an external display is connected: the capture glitch it
        # fixes only manifests there, and undocked it would just cost battery
        # (an extra fullscreen composite pass per frame instead of direct
        # scanout). See setCompositionForce() for the why.
        self.force_composition = False
        # Disable HDR only while Sunshine is running.
        self.disable_hdr = False
        self._hdr_original = None

        # Watcher task following dock changes and re-asserting the composition
        # override after boot, see _applyCompositionForce()
        self._composition_watch_task = None
        # The value we last wrote to the GAMESCOPE_COMPOSITE_FORCE atom, or
        # None if we have not written it yet (then the actual value is
        # whatever gamescope initialized it to)
        self._composition_applied = None
        # Remaining atom verification reads after a write, see
        # _reconcileCompositionForce()
        self._composition_verify_remaining = 0
        # Whether the display-detection failure has already been logged, so a
        # persistent failure does not spam the log from the watcher loop
        self._display_check_warned = False

        sslContext = ssl.create_default_context()
        sslContext.check_hostname = False
        sslContext.verify_mode = ssl.CERT_NONE

        self.opener = build_opener(NoRedirect(), HTTPSHandler(context=sslContext))

        self.environment_variables = os.environ.copy()
        # A PULSE_SERVER present in the inherited environment can only have been
        # configured deliberately (e.g. via a systemd drop-in for the Decky
        # loader service), so respect it and skip socket discovery entirely.
        external_pulse_server = os.environ.get("PULSE_SERVER")
        if external_pulse_server:
            self.logger.info(f"Using externally configured PULSE_SERVER: {external_pulse_server}")
        else:
            self.environment_variables["PULSE_SERVER"] = f"unix:{self._findPulseAudioSocketPath()}"
        # bwrap must be setuid root (Sunshine needs CAP_SYS_ADMIN for KMS/DRM
        # capture, which the setuid copy grants inside the flatpak sandbox) and
        # it is executed by the root plugin. It must therefore live in a
        # directory that (a) sits on a suid-capable filesystem and (b) is
        # writable by root only - otherwise any process running as the deck user
        # could swap the binary and have it executed as root.
        # DECKY_PLUGIN_RUNTIME_DIR is owned by (and writable to) deck, and
        # /run + /tmp are mounted nosuid, so none of those work. /var/lib is
        # root-owned on a suid-capable ext4 mount, so we use a directory there.
        self.environment_variables["FLATPAK_BWRAP"] = "/var/lib/decky-sunshine/bwrap"
        # Where plugin versions before the move to /var/lib kept the copy;
        # removed on uninstall (see removeBwrapCopy)
        runtime_dir = os.environ.get("DECKY_PLUGIN_RUNTIME_DIR")
        self.legacyBwrapPath = os.path.join(runtime_dir, "bwrap") if runtime_dir else None
        # The loader hands us an environment pointing at its own bundled
        # libraries; the system binaries we spawn must not see that.
        sanitized_library_path = self._sanitizedLibraryPath(self.environment_variables)
        if sanitized_library_path is None:
            self.environment_variables.pop("LD_LIBRARY_PATH", None)
        else:
            self.environment_variables["LD_LIBRARY_PATH"] = sanitized_library_path

    @staticmethod
    def _sanitizedLibraryPath(env: dict) -> str | None:
        """
        The LD_LIBRARY_PATH for the system binaries this plugin spawns, with the
        Decky loader's bundled libraries removed.

        The loader is a PyInstaller one-file binary: its bootloader unpacks the
        bundled libraries into a temporary directory (basename _MEI...) and points
        LD_LIBRARY_PATH at it. Plugins inherit that environment, so every
        subprocess would prefer those libraries over the system ones - which
        breaks binaries linked against newer versions: flatpak against
        libcrypto/libssl on Fedora-based systems (#114), sh/bash against
        libreadline on the Deck (see removeBwrapCopy's caller). PyInstaller keeps
        the value it replaced in LD_LIBRARY_PATH_ORIG whenever there was one; if
        there was none, the bundled entries are dropped and what remains is kept.
        :param env: The environment to derive the value from
        :return: The sanitized value, or None when nothing should be set at all
        """
        original = env.get("LD_LIBRARY_PATH_ORIG")
        if original is None:
            original = ":".join(
                entry for entry in env.get("LD_LIBRARY_PATH", "").split(":")
                # An empty entry means "the current directory" to the dynamic
                # linker, so those are dropped along with the bundled ones.
                if entry and not os.path.basename(entry.rstrip("/")).startswith("_MEI")
            )
        return original or None

    def setCredentials(self, username, password) -> str:
        """
        Set the authentication header for the controller.
        :param username: The username for authentication
        :param password: The password for authentication
        :return: The generated authentication header, or an empty string if username or password is missing
        """
        if not username or not password:
            self.logger.info("No username or password provided for setting AuthHeader")
            return ""

        credentials = f"{username}:{password}"
        base64_credentials = base64.b64encode(credentials.encode('utf-8'))
        auth_header = f"Basic {base64_credentials.decode('utf-8')}"
        self.authHeader = auth_header
        return auth_header

    def getCredentials(self) -> dict | None:
        """
        Get the current username and password from the authHeader.
        :return: A dictionary with 'username' and 'password' keys, or None if authHeader is not set or invalid
        """
        if not self.authHeader.startswith("Basic "):
            self.logger.info("AuthHeader is not set or invalid")
            return None

        base64_credentials = self.authHeader[len("Basic "):]
        try:
            credentials = base64.b64decode(base64_credentials).decode('utf-8')
            username, password = credentials.split(":", 1)
            return {"username": username, "password": password}
        except Exception as e:
            self.logger.exception("An error occurred when decoding credentials from AuthHeader", exc_info=e)
            return None

    def isSunshineRunning(self) -> bool:
        """
        Determine if Sunshine is running by inspecting 'flatpak ps'.
        :return: True if Sunshine is running, False otherwise
        """
        result = self._run_and_capture_stdout(
            ["flatpak", "ps", "--columns=application"],
            context="checking whether Sunshine is running"
        )
        return any(line.strip() == self.SunshineFlatpakAppId for line in (result or "").splitlines())

    async def isSunshineRunning_async(self) -> bool:
        """
        Async variant of isSunshineRunning that doesn't block the event loop.
        :return: True if Sunshine is running, False otherwise
        """
        return await self._to_thread(self.isSunshineRunning)

    async def areCredentialsValid_async(self) -> bool | None:
        """
        Check whether the current credentials are valid by making a request to the Sunshine server.
        :return: True if credentials are valid, False if invalid, None if Sunshine is not running or another error occurred
        """
        if not await self.isSunshineRunning_async():
            return None
        res = await self._request_async("/api/apps")
        if res.ok:
            return True
        elif res.is_unauthorized():
            return False
        return None

    async def logEnvironment_async(self) -> None:
        """
        Async variant of logEnvironment that doesn't block the event loop.
        """
        await self._to_thread(self.logEnvironment)

    def logEnvironment(self) -> None:
        """
        Log a compact block describing the runtime environment and check the
        Steam-Deck-specific assumptions this plugin makes. Decky also runs on
        Bazzite, ChimeraOS, Nobara etc., where individual assumptions can
        fail; surface that in the log at startup instead of failing in
        non-obvious ways later. Purely informational: never aborts loading.
        """
        try:
            os_release = self._readOsRelease()
            os_id = os_release.get("ID", "unknown")
            # On a Deck PRETTY_NAME is just "SteamOS", so the version and build
            # only show up here
            os_details = [f"ID={os_id}"] + [f"{key}={os_release[key]}" for key in ("VERSION_ID", "BUILD_ID")
                                            if key in os_release]
            self.logger.info(f"Environment: OS: {os_release.get('PRETTY_NAME', 'unknown')} ({', '.join(os_details)})")
            if os_id != "steamos":
                self.logger.warning("OS is not SteamOS - this plugin makes Steam-Deck-specific assumptions that may not hold here")

            vendor = self._readFirstLine("/sys/class/dmi/id/board_vendor") or "unknown"
            product = self._readFirstLine("/sys/class/dmi/id/product_name") or "unknown"
            self.logger.info(f"Environment: Hardware: {vendor} {product}, Kernel: {os.uname().release}")
            if vendor != "Valve":
                self.logger.warning("Hardware is not a Valve device - display/audio detection may behave differently")

            username = self._getSessionUsername()
            if username:
                self.logger.info(f"Environment: Session user: {username}")
            else:
                self.logger.error("No session user found (no user 'deck', no /run/user/<uid> with uid >= 1000) - audio discovery and the composition override will fail")

            self.logger.info(f"Environment: PULSE_SERVER: {self.environment_variables.get('PULSE_SERVER')}")

            self.logger.info(f"Environment: External display: {'connected' if self._isExternalDisplayConnected() else 'not connected'}")

            # The loader's bundled libraries must not appear here - if they do,
            # every subprocess we spawn is at risk (see _sanitizedLibraryPath)
            self.logger.info(f"Environment: LD_LIBRARY_PATH: {self.environment_variables.get('LD_LIBRARY_PATH', '<unset>')}")

            # Tools invoked via subprocess; without the required ones Sunshine
            # cannot be installed or started at all
            required_tools = ["flatpak", "cp", "chown", "chmod", "drm_info"]
            composition_tools = ["su", "xprop"]
            path = self.environment_variables.get("PATH", os.defpath)
            missing_required = [tool for tool in required_tools if shutil.which(tool, path=path) is None]
            missing_composition = [tool for tool in composition_tools if shutil.which(tool, path=path) is None]
            if missing_required:
                self.logger.error(f"Missing required tools: {', '.join(missing_required)} - Sunshine cannot be installed/started")
            if missing_composition:
                self.logger.warning(f"Missing tools needed only for the force-composition toggle: {', '.join(missing_composition)}")
            if not missing_required and not missing_composition:
                self.logger.info(f"Environment: Tools: all present ({', '.join(required_tools + composition_tools)})")

            if not os.path.isfile("/usr/bin/bwrap"):
                self.logger.error("/usr/bin/bwrap not found - cannot create the setuid bwrap copy Sunshine needs for KMS capture")

            bwrap_dir = os.path.dirname(self.environment_variables["FLATPAK_BWRAP"])
            mount = self._findMountEntry(bwrap_dir)
            if mount is None:
                self.logger.warning(f"Could not determine the mount hosting {bwrap_dir}")
            else:
                mount_point, fstype, options = mount
                nosuid = "nosuid" in options.split(",")
                self.logger.info(f"Environment: bwrap copy target {bwrap_dir}: mount {mount_point} ({fstype}{', nosuid' if nosuid else ''})")
                if nosuid:
                    self.logger.error(
                        f"{mount_point} is mounted nosuid - the setuid bwrap copy will not work there "
                        "and Sunshine will not be able to capture the display"
                    )
        except Exception as e:
            self.logger.exception("An error occurred when logging the environment", exc_info=e)

    def _readOsRelease(self) -> dict:
        """
        Parse /etc/os-release into a dict (values unquoted).
        :return: The parsed key/value pairs, or an empty dict if unreadable
        """
        entries = {}
        try:
            with open(self.OsReleasePath) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    entries[key] = value.strip().strip('"')
        except Exception as e:
            self.logger.exception("An error occurred when reading /etc/os-release", exc_info=e)
        return entries

    def _readFirstLine(self, path: str) -> str | None:
        """
        Read the first line of a file, e.g. a DMI attribute.
        :return: The stripped first line, or None if unreadable
        """
        try:
            with open(path) as f:
                return f.readline().strip()
        except OSError:
            return None

    def _findMountEntry(self, path: str) -> tuple[str, str, str] | None:
        """
        Find the mount responsible for the given path (the path does not have
        to exist yet) via the longest matching mount point in /proc/self/mounts,
        and the last one listed when several share it.
        :return: A tuple (mount_point, fstype, options), or None if it could not be determined
        """
        try:
            real_path = os.path.realpath(path)
            best = None
            with open(self.MountsPath) as f:
                for line in f:
                    fields = line.split()
                    if len(fields) < 4:
                        continue
                    # Special characters in mount points are octal-escaped (e.g. \040 for space)
                    mount_point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1])
                    if real_path == mount_point or real_path.startswith(mount_point.rstrip("/") + "/"):
                        # >=: a mount on top of another at the same point comes
                        # later in the file, and it is the one that is there
                        if best is None or len(mount_point) >= len(best[0]):
                            best = (mount_point, fields[2], fields[3])
            return best
        except Exception as e:
            self.logger.exception(f"An error occurred when looking up the mount for {path}", exc_info=e)
            return None

    async def ensureDependencies_async(self) -> bool:
        """
        Ensure that Sunshine and the environment are set up as expected, installing Sunshine if necessary.
        :return: True if Sunshine is installed and ready, False otherwise
        """
        if self._wasBwrapCopied():
            self.logger.info("Decky Sunshine's copy of bwrap was already obtained.")
        else:
            self.logger.info("Decky Sunshine's copy of bwrap is missing. Obtaining now...")
            installed = await self._to_thread(self._copyBwrap)
            if not installed:
                self.logger.error("Decky Sunshine's copy of bwrap could not be obtained.")
                return False
            self.logger.info("Decky Sunshine's copy of bwrap obtained successfully.")

        if await self._to_thread(self._isSunshineInstalled):
            self.logger.info("Sunshine already installed.")
            return True
        else:
            self.logger.info("Sunshine not installed. Installing...")
            installed = await self._to_thread(self._installOrUpdateSunshine)
            if not installed:
                self.logger.error("Sunshine could not be installed.")
                return False
            self.logger.info("Sunshine was installed successfully.")
            return await self._initSunshine()

    def getLanIp(self) -> str | None:
        """
        Best-effort LAN IP of this device, for showing the user a Web UI URL
        that other devices on the network can reach. Connecting a UDP socket
        sends no packets; it only makes the kernel pick the source address for
        the default route (the target is TEST-NET-1, never actually routable).
        :return: The LAN IP, or None when there is no route (e.g. no network)
        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 80))
                return s.getsockname()[0]
        except OSError as e:
            self.logger.warning(f"Could not determine the LAN IP: {e}")
            return None

    def lanWebUiOrigin(self) -> str | None:
        """
        The origin under which other devices on the network reach the Web UI,
        or None when the LAN IP cannot be determined.
        """
        ip = self.getLanIp()
        return f"https://{ip}:{self.WebUiPort}" if ip else None

    @staticmethod
    def _originMatchesAny(origin: str, allowed: list[str]) -> bool:
        """
        Whether origin is covered by one of the allowed entries, mirroring
        Sunshine's own check: exact prefix followed by ':' (port), '/' (path)
        or the end of the origin - so a port-less entry like
        https://192.0.2.5 also covers https://192.0.2.5:47990.
        """
        for entry in allowed:
            if origin == entry:
                return True
            if origin.startswith(entry) and origin[len(entry)] in ":/":
                return True
        return False

    def _readCsrfAllowedOrigins(self) -> tuple[list[str], int | None, list[str]]:
        """
        Read sunshine.conf and extract the csrf_allowed_origins option.
        :return: (all file lines, index of the option's line or None, origins)
        """
        lines = []
        if os.path.exists(self.SunshineConfigPath):
            with open(self.SunshineConfigPath) as f:
                lines = f.read().splitlines()
        for i, line in enumerate(lines):
            key, separator, value = line.partition("=")
            if separator and key.strip() == "csrf_allowed_origins":
                return lines, i, [o.strip() for o in value.split(",") if o.strip()]
        return lines, None, []

    async def isCsrfOriginAllowed_async(self, origin: str) -> bool:
        """
        See isCsrfOriginAllowed.
        """
        return await self._to_thread(lambda: self.isCsrfOriginAllowed(origin))

    def isCsrfOriginAllowed(self, origin: str) -> bool:
        """
        Whether sunshine.conf currently allows origin for CSRF-protected
        requests. This is the file's state: a running Sunshine instance only
        enforces what the file said when the instance started.
        :return: True if allowed, False if not or the config is unreadable
        """
        try:
            _, _, origins = self._readCsrfAllowedOrigins()
            return self._originMatchesAny(origin, origins)
        except OSError as e:
            self.logger.exception("Could not read csrf_allowed_origins from sunshine.conf", exc_info=e)
            return False

    async def ensureCsrfAllowedOrigin_async(self, previously_managed: str) -> tuple[str, bool]:
        """
        See ensureCsrfAllowedOrigin.
        """
        return await self._to_thread(lambda: self.ensureCsrfAllowedOrigin(previously_managed))

    def ensureCsrfAllowedOrigin(self, previously_managed: str) -> tuple[str, bool]:
        """
        Make sure csrf_allowed_origins in sunshine.conf covers this device's
        current LAN origin, so browsers on other devices may use the Web UI's
        state-changing endpoints (by default Sunshine only allows localhost
        origins, turning the Web UI read-only from anywhere else). The entry a
        previous run added (previously_managed) is replaced instead of
        accumulating stale IPs, while entries the user added are left alone -
        including a user entry that already covers the origin, in which case
        nothing is added. Sunshine reads its config at startup, so call this
        before starting it.
        :param previously_managed: The origin a previous run added, or ""
        :return: (managed, added_now): the entry the plugin now owns in the
                 file ("" if a user entry covers the origin; persist it for
                 the next run) and whether the origin's allowance was missing
                 and added just now - meaning an already running instance has
                 not loaded it. On an unknown IP or errors the file is
                 unchanged and (previously_managed, False) is returned.
        """
        origin = self.lanWebUiOrigin()
        if not origin:
            return previously_managed, False
        try:
            os.makedirs(os.path.dirname(self.SunshineConfigPath), exist_ok=True)
            lines, key_index, origins = self._readCsrfAllowedOrigins()

            changed = False
            if previously_managed and previously_managed != origin and previously_managed in origins:
                origins.remove(previously_managed)
                changed = True
            added_now = not self._originMatchesAny(origin, origins)
            if added_now:
                origins.append(origin)
                changed = True

            if changed:
                new_line = f"csrf_allowed_origins = {','.join(origins)}"
                if key_index is None:
                    lines.append(new_line)
                else:
                    lines[key_index] = new_line
                with open(self.SunshineConfigPath, "w") as f:
                    f.write("\n".join(lines) + "\n")
                self.logger.info(f"Allowed the Web UI origin {origin} for CSRF-protected requests in sunshine.conf")
            return (origin if origin in origins else ""), added_now
        except OSError as e:
            self.logger.exception("Could not update csrf_allowed_origins in sunshine.conf", exc_info=e)
            return previously_managed, False

    def ensureSystemTrayDisabled(self) -> None:
        """
        Make sure Sunshine does not try to start its system tray. Under the
        plugin it never can - Sunshine runs as root, without a desktop session
        - and from 2026.929 on Sunshine shuts itself down when its tray loop
        ends, which a tray that never started does at once. A missing key gets
        `system_tray = disabled`; a key the user set is left alone, and one
        that enables the tray is only warned about. Truthiness follows
        Sunshine's to_bool (config.cpp), compared without regard to case.
        Sunshine reads its config at startup, so call this before starting it.
        """
        try:
            lines = []
            if os.path.exists(self.SunshineConfigPath):
                with open(self.SunshineConfigPath) as f:
                    lines = f.read().splitlines()
            for line in lines:
                key, separator, value = line.partition("=")
                if separator and key.strip() == "system_tray":
                    value = value.strip().lower()
                    if value in ("true", "yes", "enable", "enabled", "on") or "1" in value:
                        self.logger.warning(
                            "system_tray is enabled in sunshine.conf. Sunshine runs without a desktop here, "
                            "so its tray cannot start, and from 2026.929 on Sunshine then shuts down right "
                            "after starting. Set system_tray = disabled, or remove the line and the plugin "
                            "will set it."
                        )
                    return
            os.makedirs(os.path.dirname(self.SunshineConfigPath), exist_ok=True)
            lines.append("system_tray = disabled")
            with open(self.SunshineConfigPath, "w") as f:
                f.write("\n".join(lines) + "\n")
            self.logger.info(
                "Set system_tray = disabled in sunshine.conf: Sunshine runs without a desktop "
                "here, and from 2026.929 on it shuts down when its tray cannot start"
            )
        except OSError as e:
            self.logger.exception("Could not check system_tray in sunshine.conf", exc_info=e)

    async def start_async(self) -> bool:
        """
        Start the Sunshine process.
        :return: True if Sunshine was started successfully or is already running, False otherwise
        """
        if await self.isSunshineRunning_async():
            # Already running (e.g. it survived a plugin_loader restart via setsid):
            # still (re)apply the composition override so the atom matches the setting.
            if self.force_composition:
                await self._applyCompositionForce()
            await self.applyHdrPreference_async()
            return True

        retry_count = 60
        wait_time = 1

        # The display check shells out to drm_info, which is not part of every
        # distribution. Without it the check can never succeed, so waiting would
        # burn the whole retry budget and then abort - Sunshine would never start
        # at all (#114). Skip the display gate in that case and wait for audio
        # only; starting without the gate is what the plugin did before #67.
        drm_info_path = shutil.which("drm_info", path=self.environment_variables.get("PATH", os.defpath))
        if drm_info_path is None:
            self.logger.warning(
                "drm_info is not installed - cannot check whether a display is ready. "
                "Starting Sunshine without that check; it may fail if no display is available yet."
            )

        # If Sunshine is started too early in the boot process, it won't find a display to connect to
        # or the audio subsystem may not be ready. Thus, we check whether both are available before
        # starting Sunshine.
        while retry_count > 0:
            display_available = True if drm_info_path is None else await self._to_thread(self._isDisplayAvailable)
            audio_available = await self._to_thread(self._isAudioAvailable)

            if display_available and audio_available:
                break

            retry_count -= 1
            if retry_count == 0:
                if not display_available:
                    self.logger.error("Aborting wait for display.")
                    return False
                if not audio_available:
                    self.logger.warning("Audio subsystem not available after waiting. Starting Sunshine anyway...")
                break

            if not display_available:
                self.logger.info(f"Display not available yet. Checking again in {wait_time} {'second' if wait_time == 1 else 'seconds'}")
            if not audio_available:
                self.logger.info(f"Audio subsystem not available yet. Checking again in {wait_time} {'second' if wait_time == 1 else 'seconds'}")

            await asyncio.sleep(wait_time)

        if display_available and audio_available:
            self.logger.info("Audio subsystem available" if drm_info_path is None else "Display and audio subsystem available")
        elif display_available and drm_info_path is not None:
            self.logger.info("Display available")

        bwrap_path = self.environment_variables["FLATPAK_BWRAP"]

        # Re-copy bwrap from the trusted system binary on every start (this also
        # picks up bwrap updates from the OS) and make it setuid root, which
        # Sunshine needs for KMS/DRM capture. This is safe because the target
        # directory is writable by root only (see __init__).
        if not await self._to_thread(self._copyBwrap):
            return False

        if not await self._to_thread(lambda: self._run_and_check(['chown', '0:0', bwrap_path], context="setting owner on bwrap to root")):
            return False

        if not await self._to_thread(lambda: self._run_and_check(['chmod', 'u+s', bwrap_path], context="setting setuid on bwrap")):
            return False

        # chmod can succeed without the setuid bit taking effect (a filesystem
        # may not store it, and on a nosuid mount it is stored but ignored at
        # exec). Sunshine would then die without a clear error (no DRM handle,
        # no encoder), so verify explicitly and fail loudly instead.
        if not await self._to_thread(lambda: self._verifySetuidBit(bwrap_path)):
            return False

        await self._to_thread(self.ensureSystemTrayDisabled)

        # Run Sunshine.
        # QT_QPA_PLATFORM: Sunshine's tray is Qt-based and aborts the whole
        # process when Qt finds no usable platform plugin. We run it as root
        # with no session of our own, so there is nothing for Qt to draw on -
        # say so explicitly rather than let it search and die. Sunshine detects
        # that situation itself when no display variable is set at all, but
        # relying on that would make us depend on a check we do not own. With
        # system_tray disabled Qt is never started; this still covers a user
        # who turns the tray back on.
        try:
            subprocess.Popen(["flatpak", "run", "--system", "--socket=wayland",
                              "--env=QT_QPA_PLATFORM=offscreen", self.SunshineFlatpakAppId],
                             env=self.environment_variables,
                             start_new_session=True)
        except Exception as e:
            self.logger.exception("An error occurred when starting Sunshine", exc_info=e)
            return False

        # Wait for Sunshine to start
        retry_count = 20
        wait_time = 0.25
        waiting_since = time.monotonic()
        while not await self.isSunshineRunning_async() and retry_count > 0:
            retry_count -= 1
            if retry_count == 0:
                self.logger.error("Aborting wait for Sunshine process to start.")
                return False
            await asyncio.sleep(wait_time)
        self.logger.info(f"Sunshine process found after {time.monotonic() - waiting_since:.1f} seconds")

        # The process shows up a moment before the Web UI listens, and a start
        # that reported back in that gap would send the panel's first status
        # poll into a refused connection - an error in the log for a Sunshine
        # that was merely still coming up. A Web UI that does not answer in
        # time still counts as started, because the process is running:
        # failing the start would record "stop" as the user's intent and leave
        # the crash watch unarmed.
        web_ui_timeout = 30
        waiting_since = time.monotonic()
        while True:
            if await self._to_thread(self._isWebUiReachable):
                self.logger.info(f"Sunshine's Web UI is up after {time.monotonic() - waiting_since:.1f} seconds")
                break
            if not await self.isSunshineRunning_async():
                self.logger.error("Sunshine exited before its Web UI came up")
                return False
            if time.monotonic() - waiting_since >= web_ui_timeout:
                self.logger.warning(f"Sunshine is running, but its Web UI did not answer within {web_ui_timeout} seconds")
                break
            await asyncio.sleep(wait_time)

        if self.force_composition:
            await self._applyCompositionForce()
        await self.applyHdrPreference_async()

        return True

    def _isWebUiReachable(self) -> bool:
        """
        Whether something accepts connections on the Web UI port. A plain TCP
        connect rather than a request: a refused request is exactly what
        _request logs as an error, and on localhost a closed port answers at
        once, so this costs well under a millisecond either way.
        """
        try:
            socket.create_connection(("127.0.0.1", self.WebUiPort), timeout=1).close()
            return True
        except OSError:
            return False

    async def stop_async(self) -> bool:
        """
        Stop the Sunshine process.
        :return: True if Sunshine was stopped successfully or wasn't running, False otherwise
        """
        # Stop the watcher before releasing the override, so it cannot
        # re-assert the old value concurrently to the release below.
        await self._cancelCompositionWatch()

        # Restore gamescope HDR as stop begins, then again after Sunshine exits
        # below. Some gamescope/session setups recreate this atom while
        # Sunshine is being torn down.
        if self._hdr_original == 1:
            await self._restoreHdr_async()

        # Release the gamescope composition override when stopping, so the
        # direct-scanout power optimization is restored once we're not streaming.
        # Only when the override was (or may have been) applied: otherwise every
        # stop would spawn a su/xprop subprocess (and log an error on systems
        # where that fails) even though the override never took effect.
        # Disabling the toggle while Sunshine is running is already handled
        # live via applyCompositionPreference_async.
        if self.force_composition and self._composition_applied is not False:
            if await self.setCompositionForce_async(False):
                self._composition_applied = False

        if not await self.isSunshineRunning_async():
            self._clearHdrSnapshot()
            return True

        await self._to_thread(lambda: self._run_and_check(["flatpak", "kill", self.SunshineFlatpakAppId], context="killing Sunshine via flatpak"))

        retry_count = 20
        wait_time = 0.25
        waiting_since = time.monotonic()
        while await self.isSunshineRunning_async() and retry_count > 0:
            retry_count -= 1
            if retry_count == 0:
                self.logger.error("Aborting wait for Sunshine process to end.")
                return False
            await asyncio.sleep(wait_time)
        self.logger.info(f"Sunshine process ended after {time.monotonic() - waiting_since:.1f} seconds")

        if self._hdr_original == 1:
            await self._restoreHdr_async()
        self._clearHdrSnapshot()

        return True

    def setCompositionForce(self, enabled: bool) -> bool:
        """
        Force gamescope to always composite instead of using its direct-scanout
        (single-plane) optimization, by setting the GAMESCOPE_COMPOSITE_FORCE
        root-window atom on its XWayland display.

        Why this exists: in Game Mode (embedded gamescope) the `--force-composition`
        flag and gamescopectl convars are ignored — root-window atoms override them.
        When gamescope drops to direct scanout of a smaller buffer (e.g. when the
        mouse cursor auto-hides), Sunshine's KMS capture streams that stretched and
        mis-scaled — most visibly when docked, where the image is squeezed into part
        of the external screen with the right side stretched across the rest.
        Forcing composition keeps the captured geometry consistent.

        It is applied on stream start and cleared on stop, so gamescope's
        power-saving direct scanout is only disabled while actually streaming.

        Sunshine runs as root, so the atom must be set as the session user
        on DISPLAY :0.
        """
        value = "1" if enabled else "0"
        username = self._getSessionUsername()
        if not username:
            self.logger.warning(f"No session user found for setting GAMESCOPE_COMPOSITE_FORCE={value}")
            return False
        cmd = [
            "su", username, "-c",
            "DISPLAY=:0 xprop -root -f GAMESCOPE_COMPOSITE_FORCE 32c "
            "-set GAMESCOPE_COMPOSITE_FORCE " + value,
        ]
        return self._run_and_check(
            cmd, context=f"setting GAMESCOPE_COMPOSITE_FORCE={value}"
        )

    def _getSessionUsername(self) -> str | None:
        """
        Determine the user owning the gamescope session. On the Steam Deck this
        is 'deck', but as in the audio socket discovery it must not be
        hardcoded: other systems may use a different user, so fall back to the
        owner of the first regular user's runtime directory.
        :return: The username, or None if no regular user was found
        """
        try:
            return pwd.getpwnam("deck").pw_name
        except KeyError:
            pass

        # Sort numerically by UID for a reproducible search order, as in
        # _expandSocketPattern
        uid_matches = (re.match(r"^/run/user/(\d+)$", path) for path in glob.glob("/run/user/*"))
        uids = sorted(int(match.group(1)) for match in uid_matches if match)
        for uid in uids:
            if uid < 1000:
                continue
            try:
                return pwd.getpwuid(uid).pw_name
            except KeyError:
                continue
        return None

    async def setCompositionForce_async(self, enabled: bool) -> bool:
        """
        Async variant of setCompositionForce that doesn't block the event loop.
        """
        return await self._to_thread(lambda: self.setCompositionForce(enabled))

    def setHdrEnabled(self, enabled: bool) -> bool:
        """Set gamescope's HDR state on the session user's XWayland display."""
        value = "1" if enabled else "0"
        username = self._getSessionUsername()
        if not username:
            self.logger.warning(f"No session user found for setting GAMESCOPE_DISPLAY_HDR_ENABLED={value}")
            return False
        cmd = [
            "su", username, "-c",
            "DISPLAY=:0 xprop -root -f GAMESCOPE_DISPLAY_HDR_ENABLED 32c "
            "-set GAMESCOPE_DISPLAY_HDR_ENABLED " + value,
        ]
        return self._run_and_check(cmd, context=f"setting GAMESCOPE_DISPLAY_HDR_ENABLED={value}")

    def _getHdrEnabled(self) -> int | None:
        """Read gamescope's current HDR atom, or None when it is unavailable."""
        username = self._getSessionUsername()
        if not username:
            return None
        result = self._run_and_capture_stdout(
            ["su", username, "-c", "DISPLAY=:0 xprop -root GAMESCOPE_DISPLAY_HDR_ENABLED"],
            context="reading GAMESCOPE_DISPLAY_HDR_ENABLED",
        )
        if result is None:
            return None
        value_match = re.search(r"=\s*(\d+)", result)
        return int(value_match.group(1)) if value_match else None

    async def setHdrEnabled_async(self, enabled: bool) -> bool:
        return await self._to_thread(lambda: self.setHdrEnabled(enabled))

    async def _getHdrEnabled_async(self) -> int | None:
        return await self._to_thread(self._getHdrEnabled)

    async def applyHdrPreference_async(self) -> None:
        """Apply the HDR preference while Sunshine is running."""
        if self._hdr_original is None:
            original = await self._getHdrEnabled_async()
            if original is None:
                self.logger.warning("Could not read GAMESCOPE_DISPLAY_HDR_ENABLED; leaving HDR unchanged")
                return
            self._hdr_original = original
        if self.disable_hdr and self._hdr_original == 1:
            await self.setHdrEnabled_async(False)
        elif not self.disable_hdr and self._hdr_original == 1:
            await self._restoreHdr_async()

    async def _restoreHdr_async(self) -> None:
        """Restore HDR only when it was enabled at Sunshine start."""
        if self._hdr_original == 1:
            await self.setHdrEnabled_async(True)

    def _clearHdrSnapshot(self) -> None:
        self._hdr_original = None

    def loadHdrSnapshot(self, original: int | None) -> None:
        """Restore a captured pre-stream HDR value after a plugin restart."""
        if original in (0, 1):
            self._hdr_original = original

    async def applyCompositionPreference_async(self) -> None:
        """
        Bring the composition override in line with the force_composition flag
        while Sunshine is running: apply per dock state and start the watcher
        when enabled, stop the watcher and release the override when disabled.
        """
        if self.force_composition:
            await self._applyCompositionForce()
        else:
            await self._cancelCompositionWatch()
            if self._composition_applied is not False:
                if await self.setCompositionForce_async(False):
                    self._composition_applied = False

    async def _applyCompositionForce(self) -> None:
        """
        Apply the composition override according to the current dock state and
        start the watcher that keeps it that way (see _watchCompositionForce).
        """
        await self._reconcileCompositionForce()
        if self._composition_watch_task is None or self._composition_watch_task.done():
            loop = asyncio.get_event_loop()
            self._composition_watch_task = loop.create_task(self._watchCompositionForce())

    async def _watchCompositionForce(self) -> None:
        """
        Follow dock changes and keep the override asserted while it is wanted.
        The dock state is a cheap sysfs read every tick; the atom itself (an
        xprop subprocess) is only re-read for a bounded window after each
        write, because on a cold boot gamescope's own session initialization
        can (re)create the atom with value 0 shortly after our write - a
        single write is not trustworthy there. Sunshine's liveness is polled
        on a coarser grid (a flatpak subprocess); if it died externally the
        override is released here, since no stop_async will run.
        """
        tick = 0
        while True:
            await asyncio.sleep(5)
            tick += 1
            if not self.force_composition:
                return
            if tick % 6 == 0 and not await self.isSunshineRunning_async():
                if self._composition_applied:
                    self.logger.info("Sunshine is gone - releasing the composition override")
                    if await self.setCompositionForce_async(False):
                        self._composition_applied = False
                return
            await self._reconcileCompositionForce()

    async def _reconcileCompositionForce(self) -> None:
        """
        Write the composition override the current dock state calls for, if it
        differs from what we last wrote (an unknown last value counts as
        differing, so the first reconcile after a start always writes). After
        a write, re-verify the atom for a bounded window against gamescope's
        boot-time reset, see _watchCompositionForce.
        """
        docked = await self._to_thread(self._isExternalDisplayConnected)
        if docked != self._composition_applied:
            self.logger.info(
                f"{'Applying' if docked else 'Releasing'} the composition override "
                f"(external display {'connected' if docked else 'not connected'})"
            )
            if await self.setCompositionForce_async(docked):
                self._composition_applied = docked
            # 24 checks every 5 seconds: covers the window between the plugin
            # applying the override early in the boot process and the
            # gamescope session finishing its initialization.
            self._composition_verify_remaining = 24 if docked else 0
        elif docked and self._composition_verify_remaining > 0:
            self._composition_verify_remaining -= 1
            value = await self._to_thread(self._getCompositionForce)
            if value is not None and value != 1:
                self.logger.info("GAMESCOPE_COMPOSITE_FORCE was reset (likely by gamescope session initialization) - re-asserting")
                if await self.setCompositionForce_async(True):
                    self._composition_verify_remaining = 24

    async def _cancelCompositionWatch(self) -> None:
        if self._composition_watch_task is not None:
            self._composition_watch_task.cancel()
            try:
                await self._composition_watch_task
            except asyncio.CancelledError:
                pass
            self._composition_watch_task = None

    def _isExternalDisplayConnected(self) -> bool:
        """
        Check whether an external display is connected, via the DRM connector
        status in sysfs. Internal panels (eDP on the Deck and most handhelds,
        LVDS/DSI on some others) are excluded; everything else counts as
        external, which also covers systems without an internal panel (HTPC) -
        there an enabled override is then simply always applied.
        On errors, external is assumed, so an enabled toggle falls back to the
        pre-dock-detection behavior (always applied) instead of silently never
        applying the fix.
        :return: True if an external display is connected, False otherwise
        """
        try:
            for status_path in glob.glob("/sys/class/drm/card*-*/status"):
                # Connector directories are named e.g. card0-eDP-1, card1-DP-2
                connector = os.path.basename(os.path.dirname(status_path)).split("-", 1)[1]
                if connector.startswith(("eDP", "LVDS", "DSI", "Writeback")):
                    continue
                with open(status_path) as f:
                    if f.read().strip() == "connected":
                        self._display_check_warned = False
                        return True
            self._display_check_warned = False
            return False
        except Exception as e:
            if not self._display_check_warned:
                self.logger.exception("Could not determine the external display state - assuming one is connected", exc_info=e)
                self._display_check_warned = True
            return True

    def _getCompositionForce(self) -> int | None:
        """
        Read the current value of the GAMESCOPE_COMPOSITE_FORCE atom.
        :return: The value, 0 if the atom does not exist, or None if it could not be read
        """
        username = self._getSessionUsername()
        if not username:
            return None
        result = self._run_and_capture_stdout(
            ["su", username, "-c", "DISPLAY=:0 xprop -root GAMESCOPE_COMPOSITE_FORCE"],
            context="reading GAMESCOPE_COMPOSITE_FORCE"
        )
        if result is None:
            return None
        value_match = re.search(r"=\s*(\d+)", result)
        # A missing atom means gamescope (re)started without the override
        return int(value_match.group(1)) if value_match else 0

    async def getPendingPairings_async(self) -> list | None:
        """
        List the pairing requests clients have opened and that wait for a PIN.
        :return: The requests as Sunshine lists them (id, name, address; oldest
            first), or None if they could not be read
        """
        res = await self._request_async("/api/pin")
        pairings = res.data.get("pairings") if res.ok else None
        if not isinstance(pairings, list):
            self.logger.error("Could not read the pending pairing requests")
            return None
        return pairings

    async def pair_async(self, pairing_id, pin, client_name) -> bool:
        """
        Send a PIN and client name for a pending pairing request to Sunshine.
        :param pairing_id: The id of the pending request the PIN belongs to
        :param pin: The PIN to send
        :param client_name: The client_name to send
        :return: True if the Sunshine reported a successful pairing, False otherwise
        """
        if not pairing_id or not pin or not client_name:
            self.logger.info("No pairing request, pin or client name provided for pairing")
            return False

        res = await self._request_async("/api/pin", {"pairing_id": pairing_id, "pin": pin, "name": client_name},
                                        timeout=self.PairingTimeout)
        if not res.ok:
            self.logger.error("Failed to send PIN and client name to Sunshine")
            return False
        if res.data.get("status") is not True:
            self.logger.info("Sunshine did not complete the pairing")
            return False
        return True

    async def cancelPairing_async(self, pairing_id) -> bool:
        """
        Cancel a pending pairing request, so the client can start a new one.
        :param pairing_id: The id of the pending request
        :return: True if Sunshine cancelled it, False otherwise
        """
        if not pairing_id:
            return False
        res = await self._request_async("/api/pin", {"pairing_id": pairing_id}, method="DELETE")
        if not res.ok or res.data.get("status") is not True:
            self.logger.error(f"Sunshine did not cancel pairing request {pairing_id}")
            return False
        return True

    async def getSunshineVersionInfo_async(self) -> dict:
        """
        Async variant of getSunshineVersionInfo that doesn't block the event loop.
        """
        return await self._to_thread(self.getSunshineVersionInfo)

    def getSunshineVersionInfo(self) -> dict:
        """
        Get the installed Sunshine version and, if an update is pending, the
        version that update would install.

        The two answers come from different places, and only one of them is
        independent of a cache:
        - Whether an update exists comes from the remote's ostree summary and
          holds up even with no appstream data cached at all.
        - Every version string flatpak prints comes from that cached appstream
          data, which only 'flatpak update --appstream' refreshes. That is not
          a quirk of remote-ls: remote-info drops its Version line entirely
          when the cache is gone, so there is no cache-free string to switch to.
        Hence decide from the summary, and refresh the appstream only when its
        label is about to be shown and the data is as old as flatpak itself
        allows - scoped to the remote Sunshine comes from, not to every remote
        installed. Not by what the label says: a rebuild carries the installed
        version, and refreshing for it on every panel open would go on for as
        long as it is not installed.
        :return: A dict with 'current_version', 'update_available' and
                 'update_version'
        """
        installed = self._getInstalledSunshineInfo()
        current_version = installed.get("version")
        origin = installed.get("origin")

        update_available, update_version = self._getRemoteUpdateInfo()

        age = self._getAppstreamAge(origin) if origin else None
        if update_available and (age is None or age >= self.AppstreamMaxAge):
            self.logger.info(
                f"The update is labelled {update_version or 'with no version'}; refreshing the "
                f"appstream data of {origin or 'every remote'}, which is "
                + ("of unknown age" if age is None else f"{age / 3600:.0f} hours old")
            )
            refreshed = self._run_and_check(
                ["flatpak", "update", "--appstream"] + ([origin] if origin else []),
                context="refreshing Flatpak appstream data"
            )
            if refreshed and origin and not os.path.isfile(self._appstreamTimestampPath(origin)):
                self.logger.warning(
                    f"Refreshed the appstream data of {origin}, but there is no timestamp at "
                    f"{self._appstreamTimestampPath(origin)} - every check with an update "
                    f"pending will refresh it again"
                )
            # Only the label is read again. Whether there is an update was
            # answered above, and a second read that fails - the network gone
            # in between - would answer no and hide it.
            _, update_version = self._getRemoteUpdateInfo()

        return {
            "current_version": current_version,
            "update_available": update_available,
            "update_version": update_version
        }

    def _appstreamTimestampPath(self, origin: str) -> str:
        """
        The file flatpak rewrites on every appstream refresh of a remote that
        succeeds - it goes by this one itself (get_appstream_timestamp).
        """
        return os.path.join(self.FlatpakSystemPath, "appstream", origin, os.uname().machine, ".timestamp")

    def _getAppstreamAge(self, origin: str) -> float | None:
        """
        How long ago the appstream data of a remote was last refreshed.
        :return: The age in seconds, or None when it is not known: no refresh
                 has succeeded yet, or the timestamp lies in the future, which
                 flatpak treats as too old as well
        """
        try:
            age = time.time() - os.stat(self._appstreamTimestampPath(origin)).st_mtime
        except OSError:
            return None
        return age if age >= 0 else None

    def _getInstalledSunshineInfo(self) -> dict:
        """
        Read the installed Sunshine's version and origin remote from
        'flatpak info'. The origin scopes the appstream refresh in
        getSunshineVersionInfo to the remote that matters.
        :return: A dict with 'version' and 'origin' where present; empty if
                 Sunshine is not installed or the command failed
        """
        result = self._run_and_capture_stdout(
            ["flatpak", "info", "--system", self.SunshineFlatpakAppId],
            context="getting Sunshine version info"
        )

        wanted = ("version", "origin")
        info = {}
        for line in (result or "").splitlines():
            key, separator, value = line.partition(":")
            key = key.strip().lower()
            if separator and key in wanted:
                info[key] = value.strip()
        return info

    def _getRemoteUpdateInfo(self) -> tuple[bool, str | None]:
        """
        Ask the remotes whether an update for Sunshine is pending and which
        version string the cached appstream data labels it with.
        :return: (update pending, version label or None). The label is None
                 when no appstream data is cached; the pending update is
                 reported either way.
        """
        result = self._run_and_capture_stdout(
            ["flatpak", "remote-ls", "--app", "--updates", "--system", "--columns=application,version"],
            context="checking for Sunshine updates"
        )
        if result is None:
            return False, None

        for line in result.splitlines():
            columns = line.split()
            if columns and columns[0] == self.SunshineFlatpakAppId:
                # Without cached appstream data the version column is empty and
                # the line consists of the application id alone
                return True, columns[1] if len(columns) > 1 else None
        return False, None

    async def updateSunshine_async(self) -> bool:
        """
        Update Sunshine to the latest version, and leave it running or stopped
        as it was found.
        :return: True if the update was successful, False otherwise
        """
        was_running = await self.isSunshineRunning_async()
        if was_running:
            stopped = await self.stop_async()
            if not stopped:
                self.logger.error("Couldn't stop Sunshine for update")
                return False
            self.logger.info("Sunshine stopped for update. Installing update now...")
        else:
            self.logger.info("Sunshine is not running. Installing update now...")
        installed = await self._to_thread(self._installOrUpdateSunshine)
        if not installed:
            self.logger.error("Couldn't update Sunshine")
            return False
        if not was_running:
            self.logger.info("Sunshine updated successfully. It was not running before, so it stays stopped")
            return True
        self.logger.info("Sunshine updated successfully. Starting Sunshine now...")
        started = await self.start_async()
        if not started:
            self.logger.error("Couldn't start Sunshine after update")
            return False
        self.logger.info("Sunshine started after update")
        return True

    def _run(self, args: Sequence[str], context: str | None = None) -> subprocess.CompletedProcess | None:
        """
        Fire-and-forget wrapper returning CompletedProcess on success (return code == 0), else None.
        Captures stdout/stderr for callers that parse output.
        :param args: The command and its arguments to run
        :param context: A description of the context in which the command is run (for logging purposes)
        :return: The CompletedProcess if the command was successful, None otherwise
        """
        context = context or f"executing {shlex.quote(args[0])}"
        try:
            proc = subprocess.run(
                list(args),
                env=self.environment_variables,
                capture_output=True,
                text=True,
            )
        except Exception as e:
            self.logger.exception(f"An exception occurred when {context}", exc_info=e)
            return None

        if proc.returncode != 0:
            self.logger.error(
                f"The command {context} failed with return code {proc.returncode} and stderr={proc.stderr.strip()}"
            )
            return None
        return proc

    def _run_and_check(self, args: Sequence[str], context: str | None = None) -> bool:
        return self._run(args, context) is not None

    def _run_and_capture_stdout (self, args: Sequence[str], context: str | None = None) -> str | None:
        proc = self._run(args, context)
        return proc.stdout if proc else None

    async def _to_thread(self, func):
        """
        Run a blocking callable in the default executor so it doesn't block the event loop.
        :param func: The callable to run (without arguments; use a lambda to bind arguments)
        :return: The return value of the callable
        """
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, func)

    async def _request_async(self, path, data=None, method=None, timeout=5) -> RequestResult:
        """
        Make an async HTTP request to the Sunshine server.
        :param path: The path of the request
        :param data: The request data (optional)
        :param method: The HTTP method (optional; GET without data, POST with)
        :param timeout: Seconds to wait for the answer
        :return: A RequestResult
        """
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._request, path, data, method, timeout)

    def _request(self, path, data=None, method=None, timeout=5) -> RequestResult:
        """
        Make an HTTP request to the Sunshine server.
        :param path: The path of the request
        :param data: The request data (optional)
        :param method: The HTTP method (optional; GET without data, POST with)
        :param timeout: Seconds to wait for the answer
        :return: A RequestResult
        """
        try:
            request = self._createRequest(path, data, method)
            # The timeout must be passed here: OpenerDirector.open() unconditionally
            # overwrites a timeout attribute set on the Request object.
            with self.opener.open(request, timeout=timeout) as response:
                if response.getcode() != OK:
                    self.logger.error(f"Request to path '{path}' failed with code: {response.getcode()}")
                    return RequestResult.failure(RequestError.OTHER)
                encoding = response.headers.get_content_charset() or "utf-8"
                content = response.read().decode(encoding)
                return RequestResult.success(json.loads(content))

        except HTTPError as e:
            if e.code == UNAUTHORIZED:
                return RequestResult.failure(RequestError.UNAUTHORIZED)
            else:
                self.logger.error(f"HTTP error in request to path '{path}', code: {e.code}, reason: {e.reason}")
                return RequestResult.failure(RequestError.OTHER)

        except URLError as e:
            # Check if the reason is a connection refusal,
            # which means Sunshine's web server is not running (yet)
            if isinstance(e.reason, ConnectionRefusedError) or (
                isinstance(e.reason, OSError) and getattr(e.reason, "errno", None) == 111
            ):
                self.logger.error(f"Server not reachable when requesting path '{path}': Connection refused")
                return RequestResult.failure(RequestError.UNREACHABLE)
            else:
                self.logger.error(f"URL error in request to path '{path}', reason: {e.reason}")
                return RequestResult.failure(RequestError.OTHER)

        except Exception as e:
            self.logger.exception(f"An error occurred when performing a request to path '{path}'", exc_info=e)
            return RequestResult.failure(RequestError.OTHER)

    def _createRequest(self, path, data=None, method=None) -> Request:
        """
        Create a Request with necessary headers and set the data accordingly.
        :param path: The path of the request
        :param data: The data to send to the server (optional)
        :param method: The HTTP method (optional; GET without data, POST with)
        :return: A configured Request object
        """
        sunshineBaseUrl = "https://127.0.0.1:47990"
        url = sunshineBaseUrl + path
        request = Request(url, method=method)
        request.add_header("User-Agent", "decky-sunshine")
        request.add_header("Connection", "keep-alive")
        request.add_header("Accept", "application/json, */*; q=0.01")
        request.add_header("Authorization", self.authHeader)
        if data:
            request.add_header("Content-Type", "application/json")
            request.data = json.dumps(data).encode('utf-8')
        return request

    def _findPulseAudioSocketPath(self) -> str:
        """
        Find the PulseAudio protocol socket path (on PipeWire systems provided
        by pipewire-pulse). Searches common locations and returns the first
        connectable socket found.
        Note that pipewire-0 sockets are deliberately not considered: PULSE_SERVER
        must point to a socket speaking the PulseAudio protocol, while pipewire-0
        speaks the PipeWire native protocol -- it would accept a connection but be
        unusable for Sunshine's libpulse client.
        :return: The socket path in the format "/path/to/socket", or a default path if not found
        """
        # Try to get XDG_RUNTIME_DIR first, which is the standard location
        xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR")

        # Build socket patterns to check (in order of preference)
        socket_patterns = []

        # If XDG_RUNTIME_DIR is set and it's not root's directory, prioritize it
        if xdg_runtime_dir and '/run/user/0' not in xdg_runtime_dir:
            socket_patterns.append(f"{xdg_runtime_dir}/pulse/native")

        # Next, add the socket directories for the user 'deck'.
        # Note that we determine the UID of the specific user 'deck' here to prioritize it,
        # as on systems other than the Steam Deck another user might be used,
        # and thus the default UID 1000 must not be hardcoded.
        deck_uid = None
        try:
            deck_user = pwd.getpwnam('deck')
            deck_uid = deck_user.pw_uid
            socket_patterns.append(f"/run/user/{deck_uid}/pulse/native")
        except KeyError:
            # User 'deck' does not exist, which is expected on non-Steam Deck systems
            pass

        # Finally, add all /run/user/*/pulse/native socket directories.
        # This will find sockets for any user (1000, 1001, etc.)
        socket_patterns.extend([
            "/run/user/*/pulse/native",
            "/tmp/pulse-*/native",
        ])

        # Build a duplicate-free candidate list before probing: the same path can
        # arrive via several patterns (e.g. XDG_RUNTIME_DIR, the deck user entry
        # and the /run/user/* glob), and each socket should only get one connect
        # attempt and appear only once in the fallback log below.
        candidate_paths = []
        for pattern in socket_patterns:
            matches = self._expandSocketPattern(pattern) if '*' in pattern else [pattern]
            for socket_path in matches:
                if socket_path not in candidate_paths:
                    candidate_paths.append(socket_path)

        existing_not_connectable = []
        for socket_path in candidate_paths:
            # Skip root user's socket (uid 0)
            if '/run/user/0/' in socket_path:
                continue
            if not os.path.exists(socket_path):
                continue
            if self._canConnectToAudioSocket(socket_path):
                # Re-arm the fallback warning so a later regression is reported again
                self._socket_fallback_warned = False
                return socket_path
            existing_not_connectable.append(socket_path)

        # If no usable socket was found, return a default path
        # Try to use deck user's UID if found, otherwise use 1000
        default_uid = deck_uid if deck_uid else 1000
        default_socket = f"/run/user/{default_uid}/pulse/native"
        if existing_not_connectable:
            message = (f"PulseAudio socket(s) found but not accepting connections (yet): "
                       f"{', '.join(existing_not_connectable)} - using default: {default_socket}")
        else:
            message = f"No PulseAudio socket found, using default: {default_socket}"
        if self._socket_fallback_warned:
            self.logger.debug(message)
        else:
            self.logger.warning(message)
            self._socket_fallback_warned = True
        return default_socket

    @staticmethod
    def _expandSocketPattern(pattern: str) -> list:
        """
        Expand a glob pattern into a deterministic list of candidate socket paths.
        glob returns matches in filesystem readdir order, which is effectively
        random; sorting numerically by UID makes the search order reproducible
        across boots and systems.
        Sockets of system users (uid < 1000) are skipped: display-manager
        greeters like gdm/sddm run their own PipeWire/PulseAudio instance whose
        socket must not win over the session user's one.
        :param pattern: The glob pattern to expand
        :return: Matching paths, sorted numerically by UID (non-/run/user
                 matches such as /tmp/pulse-* sort last, lexically)
        """
        matches = []
        for socket_path in glob.glob(pattern):
            uid_match = re.match(r"^/run/user/(\d+)/", socket_path)
            uid = int(uid_match.group(1)) if uid_match else None
            if uid is not None and uid < 1000:
                continue
            matches.append((uid is None, uid or 0, socket_path))
        return [socket_path for _, _, socket_path in sorted(matches)]

    def _canConnectToAudioSocket(self, socket_path: str) -> bool:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(1)
                sock.connect(socket_path)
            return True
        except (socket.error, OSError) as e:
            self.logger.debug(f"Cannot connect to audio socket {socket_path}: {e}")
            return False
        except Exception as e:
            self.logger.exception("Unexpected error checking audio availability", exc_info=e)
            return False

    def _isDisplayAvailable(self) -> bool:
        """
        Check whether a display is available.
        :return: True, if a display is available, otherwise False.
        """
        result = self._run_and_capture_stdout(["drm_info", "-j"], context="checking for available display")

        try:
            data = json.loads(result or "{}")
        except Exception as e:
            self.logger.exception("An error occurred when parsing the output of drm_info", exc_info=e)
            data = None

        data = data or {}
        for _, card in data.items():
            for crtc in card.get("crtcs", []):
                # Sunshine checks for the crtcs of a plane with a fb_id that is not 0.
                # https://github.com/LizardByte/Sunshine/blob/6ab24491ed0463eb60c8b902e018d98be3afd06b/src/platform/linux/kmsgrab.cpp#L1620
                # If the fb_id is 0, the crtc will be skipped.
                # If no crtc with an fb_id != 0 is found on any planes of a card,
                # the card won't be added to the available cards.
                # I checked the output of drm_info directly after startup where Sunshine
                # won't be able to start correctly and later when Sunshine would be able,
                # and there was no fb_id != 0 directly after start, but only later. Thus,
                # it should be sufficient to find a single fb_id != 0 to determine that
                # Sunshine should be able to find a display as well.
                if crtc.get("fb_id", 0) != 0:
                    return True
        return False

    def _isAudioAvailable(self) -> bool:
        """
        Check whether the audio subsystem (PulseAudio/PipeWire) is available.
        This checks if the PulseAudio socket exists and is accessible, similar to
        how Sunshine checks for audio availability.
        :return: True if audio is available, otherwise False.
        """
        # An externally configured PULSE_SERVER overrides socket discovery entirely
        external_pulse_server = os.environ.get("PULSE_SERVER")
        if external_pulse_server:
            if external_pulse_server.startswith("unix:"):
                socket_path = external_pulse_server[len("unix:"):]
                if not (os.path.exists(socket_path) and self._canConnectToAudioSocket(socket_path)):
                    self.logger.debug(f"Externally configured PULSE_SERVER is not connectable (yet): {external_pulse_server}")
                    return False
            # Non-unix values (e.g. tcp:host:port) are trusted without a check
            return True

        # Re-evaluate the best socket each time, as the correct socket may not have existed on startup (cold boot)
        pulse_socket_path = self._findPulseAudioSocketPath()

        # Checking whether the socket path exists should only fail in case we had to use a default path
        if not os.path.exists(pulse_socket_path):
            self.logger.debug(f"Audio socket does not exist: {pulse_socket_path}")
            return False

        # Try to connect to the socket to verify it's actually working
        if not self._canConnectToAudioSocket(pulse_socket_path):
            return False

        # Update the environment variable if a different working socket was found so Sunshine will use it
        pulse_env_var = f"unix:{pulse_socket_path}"
        if pulse_env_var != self.environment_variables.get("PULSE_SERVER"):
            self.environment_variables["PULSE_SERVER"] = pulse_env_var
            self.logger.info(f"Updated PULSE_SERVER to {pulse_env_var}")
        return True

    def _wasBwrapCopied(self) -> bool:
        """
        Check if bwrap was copied to the expected location.
        :return: True if bwrap was copied, False otherwise
        """
        try:
            return os.path.isfile(self.environment_variables["FLATPAK_BWRAP"])
        except Exception as e:
            self.logger.exception("An error occurred when checking if bwrap was copied", exc_info=e)
        return False

    def removeBwrapCopy(self) -> bool:
        """
        Remove the directory holding the setuid-root bwrap copy. Uninstall
        counterpart to _copyBwrap: without it a setuid-root binary would
        survive the plugin's removal.
        :return: True if the copy is gone afterwards, False otherwise
        """
        result = True
        bwrap_dir = os.path.dirname(self.environment_variables["FLATPAK_BWRAP"])
        try:
            if os.path.exists(bwrap_dir):
                shutil.rmtree(bwrap_dir)
                self.logger.info(f"Removed the bwrap copy directory {bwrap_dir}")
        except Exception as e:
            self.logger.exception(f"An error occurred when removing the bwrap copy directory {bwrap_dir}", exc_info=e)
            result = False
        # Plugin versions before the move to /var/lib kept the copy in the
        # runtime dir; that stale setuid binary must not survive either. Only
        # the file is ours - the runtime dir itself belongs to the loader.
        try:
            if self.legacyBwrapPath and os.path.exists(self.legacyBwrapPath):
                os.remove(self.legacyBwrapPath)
                self.logger.info(f"Removed the legacy bwrap copy {self.legacyBwrapPath}")
        except Exception as e:
            self.logger.exception(f"An error occurred when removing the legacy bwrap copy {self.legacyBwrapPath}", exc_info=e)
            result = False
        return result

    def dispatchUninstallCleanup(self, log_path: str, hdr_original: int | None = None) -> bool:
        """
        Stop Sunshine and release the composition override from a detached
        helper process during plugin uninstall. Stopping in-process is not
        reliable there: the loader SIGKILLs the plugin process at the
        latest ~5 s after SIGTERM, and on the Deck its event loop was
        observed to stop even earlier, mid-uninstall - anything still
        needing the loop never ran. The SIGKILL only hits the plugin
        process itself (no process-group kill), so a helper in its own
        session survives and finishes the job. Nothing is left to observe
        it, so it logs to log_path - the plugin's log directory survives
        the uninstall.
        :param log_path: File the helper appends its output to
        :return: True if the helper was dispatched, False otherwise
        """
        script = (
            f'exec >> {shlex.quote(log_path)} 2>&1\n'
            'echo "$(date) - uninstall cleanup: stopping Sunshine"\n'
            f'flatpak kill {self.SunshineFlatpakAppId}\n'
        )
        username = self._getSessionUsername()
        if username:
            script += (
                f'{shlex.join(["su", username, "-c"])} "DISPLAY=:0 xprop -root '
                '-f GAMESCOPE_COMPOSITE_FORCE 32c -set GAMESCOPE_COMPOSITE_FORCE 0"\n'
            )
            if hdr_original in (0, 1):
                script += (
                    f'{shlex.join(["su", username, "-c"])} "DISPLAY=:0 xprop -root '
                    f'-f GAMESCOPE_DISPLAY_HDR_ENABLED 32c -set GAMESCOPE_DISPLAY_HDR_ENABLED {hdr_original}"\n'
                )
        else:
            script += 'echo "no session user found - not touching the composition override"\n'
        script += 'echo "$(date) - uninstall cleanup done"\n'
        try:
            # environment_variables (not the inherited env) is required here:
            # the raw environment of the PyInstaller-packed loader has
            # LD_LIBRARY_PATH pointing at its bundled libs, against which sh
            # (= bash) fails to start ("symbol lookup error: ...
            # rl_trim_arg_from_keyseq" against the bundled libreadline,
            # observed on the Deck). environment_variables is sanitized,
            # see _sanitizedLibraryPath.
            subprocess.Popen(["sh", "-c", script], env=self.environment_variables, start_new_session=True)
        except Exception as e:
            self.logger.exception("An error occurred when dispatching the uninstall cleanup helper", exc_info=e)
            return False
        self.logger.info("Dispatched the detached uninstall cleanup helper")
        return True

    def _isSunshineInstalled(self) -> bool:
        result = self._run_and_capture_stdout(
                ["flatpak", "list", "--system", "--columns=application"],
                context="checking whether Sunshine is installed"
            )
        return any(line.strip() == self.SunshineFlatpakAppId for line in (result or "").splitlines())

    def _copyBwrap(self) -> bool:
        """
        Put a fresh copy of the bwrap binary into its dedicated root-owned
        directory, by writing it next to the target and renaming it into
        place. Copying ONTO the target fails with "Text file busy" (ETXTBSY)
        whenever a process still has the old copy running as its program
        image: flatpak ps reports Sunshine as gone the moment its instance
        disappears, while the bwrap process it was exec'd from is still
        tearing down. A manual stop-then-start hides that behind the seconds
        the user needs; a restart (which is one backend call) hit it every
        time. The rename gives the new copy a new inode, so the departing
        process keeps the old one and nothing has to be waited for.
        :return: True if the copy is in place, False otherwise
        """
        bwrap_path = self.environment_variables["FLATPAK_BWRAP"]
        bwrap_dir = os.path.dirname(bwrap_path)
        try:
            os.makedirs(bwrap_dir, exist_ok=True)
            # makedirs is subject to the umask, so set the mode explicitly: the
            # directory must not be writable by anyone but root.
            os.chmod(bwrap_dir, 0o755)
        except Exception as e:
            self.logger.exception("An error occurred when creating the bwrap directory", exc_info=e)
            return False

        # Same directory, so the rename below stays within one filesystem and
        # is atomic; the caller sets ownership and the setuid bit afterwards.
        staging_path = f"{bwrap_path}.new"
        if not self._run_and_check(
                ["cp", self.BwrapSourcePath, staging_path],
                context="copying bwrap to its dedicated directory"
        ):
            self._removeIfPresent(staging_path)
            return False
        try:
            os.replace(staging_path, bwrap_path)
        except Exception as e:
            self.logger.exception(f"An error occurred when moving the bwrap copy into place at {bwrap_path}", exc_info=e)
            self._removeIfPresent(staging_path)
            return False
        return True

    def _removeIfPresent(self, path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except Exception as e:
            self.logger.exception(f"An error occurred when removing {path}", exc_info=e)

    def _verifySetuidBit(self, path: str) -> bool:
        """
        Verify that the setuid bit on the given file is set and effective.
        Checks both the mode (filesystems without setuid support drop the bit
        silently) and the nosuid mount option (the bit is stored but ignored
        at exec). See __init__ for why the bwrap copy must be setuid root.
        :return: True if the setuid bit is set and effective, False otherwise
        """
        try:
            mode = os.stat(path).st_mode
        except Exception as e:
            self.logger.exception(f"An error occurred when verifying the setuid bit on {path}", exc_info=e)
            return False

        mount = self._findMountEntry(path)
        mount_hint = f" (mount {mount[0]}, options: {mount[2]})" if mount else ""

        if not mode & stat.S_ISUID:
            self.logger.error(
                f"The setuid bit on {path} did not persist{mount_hint} - "
                "without it Sunshine cannot access the DRM framebuffer and will exit silently. "
                "The target directory may need to move to a filesystem supporting setuid."
            )
            return False

        if mount and "nosuid" in mount[2].split(","):
            self.logger.error(
                f"The filesystem containing {path} is mounted nosuid{mount_hint} - "
                "the setuid bit is ignored there, Sunshine cannot access the DRM framebuffer "
                "and will exit silently. The target directory may need to move to a mount without nosuid."
            )
            return False

        return True

    def _installOrUpdateSunshine(self) -> bool:
        """
        Install or update Sunshine using Flatpak.
        :return: True if the installation or update was successful, False otherwise
        """
        return self._run_and_check(
            ["flatpak", "install", "--system", "--noninteractive", "--or-update", self.SunshineFlatpakAppId],
            context="installing or updating Sunshine via Flatpak"
        )

    async def _initSunshine(self) -> bool:
        """
        Initialize Sunshine after a fresh installation by starting it and setting initial credentials.
        :return: True if initialization was successful, False otherwise
        """
        self.logger.info("Starting Sunshine after fresh installation")
        started = await self.start_async()
        if not started:
            self.logger.error("Sunshine could not be started after installation")
            return False

        self.logger.info("Setting initial credentials")

        username = "decky_sunshine"
        password = secrets.token_urlsafe(6) # Will create a 8 character password
        wait_time = 0.25
        retry_count = 20
        while retry_count > 0:
            res = await self._setUser_async(username, password)
            if res:
                break
            elif res is False:
                self.logger.error("Setting initial credentials failed")
                return False

            retry_count -= 1
            if retry_count == 0:
                self.logger.error("Initial credentials could not be set")
                return False
            self.logger.info(f"Setting initial credentials failed. Trying again in {wait_time} {'second' if wait_time == 1 else 'seconds'}")

            await asyncio.sleep(wait_time)

        self.logger.info(f"Initial credentials set successfully. Username: {username}, Password: {password}")
        return True

    async def _setUser_async(self, newUsername, newPassword, currentUsername = None, currentPassword = None) -> bool | None:
        """
        Set a new username and password for Sunshine.
        :param newUsername: The new username to set
        :param newPassword: The new password to set
        :param currentUsername: The current username (optional)
        :param currentPassword: The current password (optional)
        :return: True if the user was changed successfully, False if the change failed, None if no response was received
        """
        data = {
            "newUsername": newUsername,
            "newPassword": newPassword,
            "confirmNewPassword": newPassword,
        }

        if currentUsername or currentPassword:
            data["currentUsername"] = currentUsername
            data["currentPassword"] = currentPassword

        res = await self._request_async("/api/password", data)

        if not res.ok:
            self.logger.error("No response received while setting user")
            return None

        if not res.data.get("status"):
            self.logger.error("User was not changed")
            return False

        self.setCredentials(newUsername, newPassword)

        return True
