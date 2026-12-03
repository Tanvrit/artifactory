import fcntl
import os
import re
import subprocess
from pathlib import Path


def installed_ndk(directory, version):
    properties = directory / "source.properties"
    revision = f"Pkg.Revision = {version}"
    if not properties.is_file() or revision not in properties.read_text().splitlines():
        return False
    for tool in sorted(directory.glob("toolchains/llvm/prebuilt/*/bin/llvm-objcopy")):
        if tool.is_file() and os.access(tool, os.X_OK):
            result = subprocess.run([tool, "--version"], capture_output=True, timeout=15)
            if result.returncode == 0:
                return True
    return False


def main():
    sdk = Path(os.environ["ANDROID_HOME"]).resolve(strict=True)
    version = os.environ["NDK_VERSION"]
    if not re.fullmatch(r"[1-9][0-9]*\.[0-9]+\.[0-9]+", version):
        raise SystemExit("::error::Use an exact stable Android NDK revision, such as 28.2.13676358.")
    directory = sdk / "ndk" / version
    # Separate runner processes can share one SDK. The host releases this lock
    # if a build is interrupted, before another runner checks the installation.
    with (sdk / f".tanvrit-ndk-{version}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not installed_ndk(directory, version):
            subprocess.run(["sdkmanager", f"--sdk_root={sdk}", f"ndk;{version}"], check=True)
        if not installed_ndk(directory, version):
            raise SystemExit("::error::The requested Android NDK lacks a working host llvm-objcopy.")
    print(f"Verified Android NDK {version} and its host llvm-objcopy.")


if __name__ == "__main__":
    main()
