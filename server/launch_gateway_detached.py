"""
Comfy 网关脱离式启动器（带重复启动保护）。

以 DETACHED_PROCESS 方式拉起 gateway.py，网关进程不绑定任何控制台：
关闭任何 cmd / PowerShell 窗口、注销登录都不影响它继续运行。
控制台输出重定向到 logs\\gateway-console.log， PID 写入 gateway.pid。

若 8189 端口已有网关在监听，则跳过启动，避免端口冲突。
本脚本用 pythonw.exe 运行（无窗口），脚本本身不打印任何内容。
"""
import os
import socket
import subprocess
import sys

# 发布版：路径与密钥全部来自当前位置/环境变量，不写死任何本机信息。
# COMFY_PYTHON 指向整合包的 python.exe；COMFY_GATEWAY_KEY 留空则 8189 无鉴权。
BASE = os.path.dirname(os.path.abspath(__file__))
PYTHON = os.environ.get("COMFY_PYTHON", sys.executable)
LOG_DIR = os.path.join(BASE, "logs")
CONSOLE_LOG = os.path.join(LOG_DIR, "gateway-console.log")
PID_FILE = os.path.join(BASE, "gateway.pid")
GATEWAY_KEY = os.environ.get("COMFY_GATEWAY_KEY", "")


def port_in_use(port=8189):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def main():
    if port_in_use():
        # 网关已在运行，直接退出，不重复拉起。
        return
    os.makedirs(LOG_DIR, exist_ok=True)
    env = os.environ.copy()
    env["COMFY_GATEWAY_KEY"] = GATEWAY_KEY

    log = open(CONSOLE_LOG, "ab", buffering=0)

    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    proc = subprocess.Popen(
        [PYTHON, "gateway.py"],
        cwd=BASE,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=flags,
        close_fds=True,
    )

    with open(PID_FILE, "w", encoding="ascii") as f:
        f.write(str(proc.pid))


if __name__ == "__main__":
    main()
