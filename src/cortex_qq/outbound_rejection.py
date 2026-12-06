"""Permanent group rejection evidence shared by gateway and direct OneBot sends."""
import re


def group_membership_rejected(body):
    if not isinstance(body, dict):
        return False
    # Legacy IM Relay wrapped the full NapCat response under error_detail
    # while incorrectly naming the outer result "unknown".
    native = body.get('error_detail', body)
    if (not isinstance(native, dict) or native.get('status') != 'failed'
            or native.get('retcode') != 100):
        return False
    wording = native.get('wording')
    return (isinstance(wording, str) and '已被移出该群' in wording
            and re.search(r'\bresult=110\b', wording) is not None)
