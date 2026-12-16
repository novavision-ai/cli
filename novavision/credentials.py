import ipaddress
import json
import os
import stat
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import requests

CREDENTIALS_NAME = "credentials"
PROFILE_PATH = "api/auth/default/profile"
TOKEN_ENV = "NOVAVISION_TOKEN"


class CredentialsError(Exception):
    pass


class ResolvedAuth:
    def __init__(self, token=None, source=None, host=None, username=None):
        self.token = token
        self.source = source
        self.host = host
        self.username = username


def credentials_path():
    return Path.home() / ".novavision" / CREDENTIALS_NAME


PRIVATE_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".localdomain")


def is_private_host(hostname):
    """True for hosts that only exist on a private network (on-premise Suite): private or
    loopback IPs, single-label names and private DNS suffixes."""
    name = str(hostname or "").strip().lower().rstrip(".")
    if not name:
        return False
    try:
        address = ipaddress.ip_address(name.strip("[]"))
        return address.is_private or address.is_loopback or address.is_link_local
    except ValueError:
        pass
    return "." not in name or name.endswith(PRIVATE_SUFFIXES)


def canonical_host(host):
    """Normalize a suite host to https, lowercase, without a default port.

    An explicit http:// is kept only for private-network hosts (an on-premise Suite without TLS);
    every public host is moved to https so tokens never travel in clear text over the internet."""
    value = str(host or "").strip()
    if not value:
        return "https://"
    explicit_http = value.lower().startswith("http://")
    if "://" not in value:
        value = "https://" + value
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        hostname = None
        port = None
    if not hostname:
        return "https://"
    hostname = hostname.lower().rstrip(".")
    scheme = "http" if explicit_http and is_private_host(hostname) else "https"
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port not in (None, 443 if scheme == "https" else 80):
        netloc = f"{netloc}:{port}"
    path = (parts.path or "").rstrip("/")
    return f"{scheme}://{netloc}{path}"


def hosts_match(left, right):
    if not left or not right:
        return False
    return canonical_host(left) == canonical_host(right)


def load_credentials():
    path = credentials_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise CredentialsError(
            "Saved login could not be read. Run `novavision login` again."
        ) from exc
    if not isinstance(data, dict):
        raise CredentialsError(
            "Saved login could not be read. Run `novavision login` again."
        )
    token = str(data.get("token") or "").strip()
    host = str(data.get("host") or "").strip()
    if not token or not host:
        raise CredentialsError(
            "Saved login could not be read. Run `novavision login` again."
        )
    username = str(data.get("username") or "").strip() or None
    return {
        "host": canonical_host(host),
        "token": token,
        "username": username,
    }


def save_credentials(host, token, username):
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "host": canonical_host(host),
            "token": token,
            "username": username,
        },
        indent=2,
    )
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (payload + "\n").encode("utf-8"))
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        _restrict_to_owner(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    try:
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    try:
        _restrict_to_owner(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def delete_credentials():
    path = credentials_path()
    if not path.is_file():
        return False
    path.unlink()
    return True


def active_login_label():
    """Short session line, or None when there is no readable saved login."""
    try:
        saved = load_credentials()
    except CredentialsError:
        return None
    if not saved:
        return None
    username = saved.get("username") or "unknown"
    host = canonical_host(saved["host"]).split("://", 1)[-1]
    return f"{username} @ {host}"


def resolve_auth(flag_token=None, positional_token=None, env=None):
    """--token, then the legacy positional token, then NOVAVISION_TOKEN, then the saved login."""
    flag = str(flag_token or "").strip()
    if flag:
        return ResolvedAuth(token=flag, source="flag")

    positional = str(positional_token or "").strip()
    if positional:
        return ResolvedAuth(token=positional, source="positional")

    if env is None:
        env = os.environ
    env_token = str(env.get(TOKEN_ENV) or "").strip()
    if env_token:
        return ResolvedAuth(token=env_token, source="env")

    saved = load_credentials()
    if not saved:
        return ResolvedAuth()
    return ResolvedAuth(
        token=saved["token"],
        source="credentials",
        host=saved["host"],
        username=saved.get("username"),
    )


def verify_api_key(host, token, timeout=30):
    url = canonical_host(host) + "/" + PROFILE_PATH
    try:
        response = requests.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
    except requests.exceptions.RequestException:
        return None, f"Could not reach {canonical_host(host)}."

    username = _username_from_profile(response)
    if username:
        return username, None
    status = getattr(response, "status_code", None)
    detail = _response_detail(response)
    if status in (401, 403):
        return None, f"API key was rejected. {detail}"
    if status == 200:
        return None, f"Profile response did not include a username. {detail}"
    return None, f"Could not verify the API key. {detail}"


def _username_from_profile(response):
    if getattr(response, "status_code", None) != 200:
        return None
    try:
        data = response.json()
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("success") is not True:
        return None
    user = data.get("user")
    if not isinstance(user, dict):
        return None
    username = str(user.get("username") or "").strip()
    return username or None


def _response_detail(response):
    status = getattr(response, "status_code", None)
    message = None
    try:
        data = response.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        message = data.get("message") or data.get("error") or data.get("detail")
        if isinstance(message, (dict, list)):
            message = str(message)
        elif message is not None:
            message = str(message).strip() or None
    if message and status is not None:
        return f"{message} (HTTP {status})"
    if status is not None:
        return f"HTTP {status}"
    return "Request failed"


def _restrict_to_owner(path):
    """Owner-only permissions. Unix uses the mode bits; Windows uses an ACL."""
    if os.name == "nt":
        _restrict_windows_acl(path)
        return
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        raise CredentialsError(
            "Could not restrict the saved login file to your user account."
        ) from exc
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise CredentialsError(
            "Could not restrict the saved login file to your user account."
        )


def _valid_sid(value):
    """SID strings look like S-1-5-21-... A bare name is not a SID."""
    if not isinstance(value, str) or not value.startswith("S-1-"):
        return False
    parts = value[4:].split("-")
    return len(parts) >= 2 and all(part.isdigit() for part in parts)


def _windows_current_user_sid():
    """SID of this process token, or None when it cannot be read.

    icacls looks names up. When the username and the computer name are the same,
    a bare username resolves to the machine account. Granting
    that account and passing /inheritance:r removes the user's own access, and
    the next operation on the file fails with WinError 5. The token SID does
    not go through that lookup.
    """
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None

    # WinDLL exists only on Windows. Linux tests simulate os.name == "nt"
    # without this loader; a missing loader must fall back, not raise.
    windll_loader = getattr(ctypes, "WinDLL", None)
    if windll_loader is None:
        return None

    try:
        advapi32 = windll_loader("advapi32", use_last_error=True)
        kernel32 = windll_loader("kernel32", use_last_error=True)
    except (AttributeError, OSError):
        return None

    token_query = 0x0008
    token_user = 1

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TokenUser(ctypes.Structure):
        _fields_ = [("User", _SidAndAttributes)]

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    sid = None
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)
    ):
        return None
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, token_user, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token, token_user, buffer, needed.value, ctypes.byref(needed)
        ):
            return None
        sid_ptr = _TokenUser.from_buffer(buffer).User.Sid
        if not sid_ptr:
            return None
        text_ptr = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(text_ptr)):
            return None
        try:
            sid = ctypes.cast(text_ptr, ctypes.c_wchar_p).value
        finally:
            kernel32.LocalFree(text_ptr)
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
        return None
    finally:
        kernel32.CloseHandle(token)
    if not _valid_sid(sid):
        return None
    return sid


def _windows_icacls_principal():
    """Principal for icacls. *SID first; DOMAIN\\user only if the SID is unavailable."""
    sid = _windows_current_user_sid()
    if sid:
        return f"*{sid}"
    username = os.environ.get("USERNAME")
    if not username:
        raise CredentialsError(
            "Could not restrict the saved login file to your user account."
        )
    domain = os.environ.get("USERDOMAIN")
    if domain:
        return f"{domain}\\{username}"
    return username


def _restrict_windows_acl(path):
    principal = _windows_icacls_principal()
    result = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(R,W,D)"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise CredentialsError(
            "Could not restrict the saved login file to your user account."
        )
