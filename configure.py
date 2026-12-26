#!/usr/bin/env python3
"""交互生成本地部署配置，并离线检查配置与 LaunchAgent。"""

import argparse
import getpass
import ipaddress
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
import tempfile
import warnings
from xml.parsers.expat import ExpatError


ROOT = Path(__file__).resolve().parent
LOCAL_PLISTS = Path("launchd/local")
QBT_URL = "http://127.0.0.1:9876"
SSH_HOST = "127.0.0.1"
SSH_PORT = "9877"
CREDENTIALS = ("MTEAM_API_KEY", "QBT_USER", "QBT_PASS")


def required(values, key):
    value = values.get(key, "")
    if not value or value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{key} 必须填写，且不能包含行首或行尾空白及控制字符")
    return value


def valid_host(value):
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value))
    return bool(re.fullmatch(r"[a-fA-F0-9:.]+", value))


def valid_port(value):
    return bool(re.fullmatch(r"[0-9]{1,5}", value)) and 1 <= int(value) <= 65535


def validate(values):
    for key in (*CREDENTIALS, "MTEAM_WSL_HOST", "MTEAM_WSL_SSH_HOST",
                "MTEAM_WSL_HOSTKEY_ALIAS", "MTEAM_QBT_REMOTE_PORT",
                "MTEAM_SSH_KEY", "MTEAM_SAVEPATH", "MTEAM_W_PATH", "MTEAM_PYTHON"):
        required(values, key)
    for key in CREDENTIALS:
        if values[key] in {
            "your-m-team-api-key", "your-qb-user", "your-qb-password"
        }:
            raise ValueError(f"{key} 仍使用示例值")
    for key in ("MTEAM_WSL_HOST", "MTEAM_WSL_HOSTKEY_ALIAS"):
        if not valid_host(values[key]):
            raise ValueError(f"{key} 须填写主机名、SSH 别名或 IP 地址")
    user, separator, host = values["MTEAM_WSL_SSH_HOST"].partition("@")
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", user) or not separator or host != SSH_HOST:
        raise ValueError(f"MTEAM_WSL_SSH_HOST 须采用 WSL 用户名@{SSH_HOST} 格式")
    if not valid_port(values["MTEAM_QBT_REMOTE_PORT"]):
        raise ValueError("MTEAM_QBT_REMOTE_PORT 须为 1 至 65535")
    if not re.fullmatch(r"[A-Z]:/mteam-free", values["MTEAM_SAVEPATH"]):
        raise ValueError("MTEAM_SAVEPATH 须采用 W:/mteam-free 格式")
    if values["MTEAM_W_PATH"] != f"/mnt/{values['MTEAM_SAVEPATH'][0].lower()}":
        raise ValueError("MTEAM_W_PATH 须与 Windows 保存盘符对应")
    for key, expected in (("QBT_URL", QBT_URL), ("MTEAM_WSL_SSH_PORT", SSH_PORT)):
        if values.get(key) != expected:
            raise ValueError(f"{key} 须为 {expected}")
    for key in ("MTEAM_SSH_KEY", "MTEAM_PYTHON"):
        path = Path(values[key])
        if not path.is_absolute() or not path.is_file():
            raise ValueError(f"{key} 须为本机现有文件的绝对路径")
    if not os.access(values["MTEAM_PYTHON"], os.X_OK):
        raise ValueError("MTEAM_PYTHON 须可执行")


def prompt(label, default=""):
    suffix = f" [{default}]" if default else ""
    return input(f"{label}{suffix}：").strip() or default


def prompt_secret(label):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(f"{label}：")


def local_path(label, default):
    try:
        return str(Path(prompt(label, default)).expanduser().absolute())
    except RuntimeError as error:
        raise ValueError(f"{label}中的用户目录无法展开") from error


def read_settings():
    host = prompt("从 Mac 连接的 WSL 主机或 SSH 别名")
    user = prompt("WSL SSH 用户名")
    key = local_path("Mac 上的 SSH 私钥路径", "~/.ssh/id_ed25519")
    alias = prompt("WSL SSH 主机密钥别名", host)
    webui_port = prompt("Windows qBittorrent WebUI 端口", "9876")
    drive = prompt("Windows 数据盘符", "W").upper()
    if not re.fullmatch(r"[A-Z]:?", drive):
        raise ValueError("Windows 数据盘符须为 A 至 Z 中的单个字母")
    drive = drive[0]
    python = local_path("Mac 上的 Python 3 路径", sys.executable)
    return {
        "MTEAM_API_KEY": prompt_secret("M-Team API Key"),
        "QBT_USER": prompt_secret("qBittorrent 用户名"),
        "QBT_PASS": prompt_secret("qBittorrent 密码"),
        "QBT_URL": QBT_URL,
        "MTEAM_SAVEPATH": f"{drive}:/mteam-free",
        "MTEAM_W_PATH": f"/mnt/{drive.lower()}",
        "MTEAM_WSL_HOST": host,
        "MTEAM_WSL_SSH_HOST": f"{user}@{SSH_HOST}",
        "MTEAM_WSL_SSH_PORT": SSH_PORT,
        "MTEAM_WSL_HOSTKEY_ALIAS": alias,
        "MTEAM_SSH_KEY": key,
        "MTEAM_QBT_REMOTE_PORT": webui_port,
        "MTEAM_PYTHON": python,
    }


def render_plists(root, values):
    replacements = {
        "REPLACE_PROJECT_DIR": str(root),
        "REPLACE_PYTHON": values["MTEAM_PYTHON"],
        "REPLACE_SSH_KEY": values["MTEAM_SSH_KEY"],
        "REPLACE_WSL_USER": values["MTEAM_WSL_SSH_HOST"].split("@", 1)[0],
        "REPLACE_WSL_HOST": values["MTEAM_WSL_HOST"],
        "127.0.0.1:9876:127.0.0.1:9876": (
            f"127.0.0.1:9876:127.0.0.1:{int(values['MTEAM_QBT_REMOTE_PORT'])}"
        ),
    }
    pattern = re.compile("|".join(re.escape(key) for key in replacements))

    def substitute(value):
        if isinstance(value, str):
            return pattern.sub(lambda match: replacements[match[0]], value)
        if isinstance(value, list):
            return [substitute(item) for item in value]
        if isinstance(value, dict):
            return {key: substitute(item) for key, item in value.items()}
        return value

    result = {}
    for service in ("tunnel", "monitor", "seed"):
        name = f"com.smas.mteam-auto-seed.{service}.plist"
        source = root / "launchd" / f"{name}.example"
        with source.open("rb") as file:
            config = substitute(plistlib.load(file))
        if service == "tunnel":
            config["ProgramArguments"][-1:-1] = [
                "-o", f"HostKeyAlias={values['MTEAM_WSL_HOSTKEY_ALIAS']}",
            ]
        result[name] = config
    return result


def ensure_available(root):
    for relative in (Path(".env"), LOCAL_PLISTS):
        if os.path.lexists(root / relative):
            raise ValueError(f"{relative} 已存在，请使用 --check 检查现有配置")


def write_settings(root, values):
    ensure_available(root)
    validate(values)
    plists = render_plists(root, values)
    destination = root / LOCAL_PLISTS
    with tempfile.TemporaryDirectory(prefix=".configure-", dir=root) as temporary:
        stage = Path(temporary)
        fd = os.open(stage / ".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            for key, value in values.items():
                file.write(f"{key}={value}\n")
        for name, config in plists.items():
            with (stage / name).open("wb") as file:
                plistlib.dump(config, file)
        destination.mkdir()
        installed = []
        try:
            for name in plists:
                target = destination / name
                os.link(stage / name, target)
                installed.append(target)
            os.link(stage / ".env", root / ".env")
        except OSError:
            for target in installed:
                target.unlink()
            destination.rmdir()
            raise


def check_settings(root):
    env_path = root / ".env"
    mode = env_path.lstat().st_mode
    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
        raise ValueError(".env 须为权限 0600 的普通文件")
    values = {}
    for number, line in enumerate(env_path.read_text(encoding="utf-8").split("\n"), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in values:
            raise ValueError(f".env 第 {number} 行的变量名格式无效或重复")
        values[key] = value.strip()
    validate(values)
    for name, expected in render_plists(root, values).items():
        with (root / LOCAL_PLISTS / name).open("rb") as file:
            if plistlib.load(file) != expected:
                raise ValueError(f"{name} 与 .env 或项目模板不一致")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="离线检查现有配置及生成的 plist")
    args = parser.parse_args()
    try:
        if args.check:
            check_settings(ROOT)
            print("本地配置及三份 LaunchAgent 已通过离线检查。")
        else:
            ensure_available(ROOT)
            write_settings(ROOT, read_settings())
            print("已生成 .env 和 launchd/local/ 下的三份 LaunchAgent。")
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("配置已取消，需要在支持隐藏输入的终端运行。", file=sys.stderr)
        return 1
    except (plistlib.InvalidFileException, UnicodeError, ExpatError):
        print("配置或 plist 文件格式无效。", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"配置失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
