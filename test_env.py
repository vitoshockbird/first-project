"""Verify that tkinter, Pillow (PIL), and Google API packages can be imported."""

from importlib.metadata import version
import sys


def main() -> int:
    print(f"Python executable: {sys.executable}")
    print(f"Python version: {sys.version.split()[0]}")

    try:
        import tkinter

        print(f"[OK] tkinter (Tk version: {tkinter.TkVersion})")
    except Exception as exc:
        print(f"[FAIL] tkinter: {exc}")
        return 1

    try:
        import PIL
        from PIL import Image

        print(f"[OK] Pillow / PIL (version: {PIL.__version__}, Image: {Image.__name__})")
    except Exception as exc:
        print(f"[FAIL] Pillow / PIL: {exc}")
        return 1

    try:
        import googleapiclient
        from googleapiclient.discovery import build

        pkg_ver = version("google-api-python-client")
        print(
            f"[OK] google-api-python-client (version: {pkg_ver}, module: {googleapiclient.__name__}, build: {build.__name__})"
        )
    except Exception as exc:
        print(f"[FAIL] google-api-python-client: {exc}")
        return 1

    try:
        import google_auth_httplib2

        pkg_ver = version("google-auth-httplib2")
        print(f"[OK] google-auth-httplib2 (version: {pkg_ver}, module: {google_auth_httplib2.__name__})")
    except Exception as exc:
        print(f"[FAIL] google-auth-httplib2: {exc}")
        return 1

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow

        pkg_ver = version("google-auth-oauthlib")
        print(f"[OK] google-auth-oauthlib (version: {pkg_ver}, class: {InstalledAppFlow.__name__})")
    except Exception as exc:
        print(f"[FAIL] google-auth-oauthlib: {exc}")
        return 1

    print("\nAll required packages imported successfully!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
