"""The Gemini API key, kept in Windows Credential Manager.

It is encrypted by Windows for this user account and never written to the
settings file, the journal or the repository. GEMINI_API_KEY in the
environment wins when set, for scripts and tests.
"""

import os

TARGET = "Skydeck/gemini-api-key"


def read():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    try:
        import win32cred

        blob = win32cred.CredRead(TARGET, win32cred.CRED_TYPE_GENERIC)["CredentialBlob"]
        return (blob.decode("utf-16-le") if isinstance(blob, bytes) else str(blob)).strip()
    except Exception:  # not saved, or no Credential Manager
        return ""


def write(key):
    """Save the key, or remove it when `key` is empty. True when it is stored as asked."""
    import win32cred

    key = key.strip()
    try:
        if key:
            win32cred.CredWrite(
                {
                    "Type": win32cred.CRED_TYPE_GENERIC,
                    "TargetName": TARGET,
                    "UserName": "gemini",
                    "CredentialBlob": key,
                    "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                    "Comment": "Gemini API key for Skydeck",
                },
                0,
            )
        else:
            try:
                win32cred.CredDelete(TARGET, win32cred.CRED_TYPE_GENERIC)
            except Exception:  # there was none
                pass
        return True
    except Exception:
        return False
