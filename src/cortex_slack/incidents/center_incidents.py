"""Thin bootstrap for the Center-owned, harness-independent incident interface."""
from cortex.paths import setting as host_setting
from cortex import paths
from pathlib import Path
import sys

CENTER = paths.service_tools() / 'infra-incidents'
PREFIX = 'center-incident:'
SENDER = host_setting('CORTEX_INCIDENT_SENDER', 'cortex-host-incidents')

def bind_task(task, cfg):
    if not task['event_id'].startswith(PREFIX) and task.get('sender') != SENDER:
        return task
    if str(CENTER) not in sys.path:
        sys.path.insert(0, str(CENTER))
    from engine.companion import bind_task as bind_center
    return bind_center(task, cfg)


def report_legacy(*args, **kwargs):
    if str(CENTER) not in sys.path:
        sys.path.insert(0, str(CENTER))
    from infra_incidents_sdk.legacy import forward
    return forward(*args, **kwargs)


def install_logging(cfg):
    """New worker hook only; existing workers/ingress keep their loaded code."""
    if str(CENTER) not in sys.path:
        sys.path.insert(0, str(CENTER))
    import logging
    from infra_incidents_sdk import LoggingErrorHandler
    handler=LoggingErrorHandler(service_name='slack-worker',workspace=cfg['workspace'],
        log_file_path=str(paths.setting('CORTEX_INCIDENT_SDK_LOG',
                                        paths.resolve_state_dir() / 'infra-incidents/sdk-errors.log')),
        mirror=True)
    logging.getLogger().addHandler(handler)
    return handler


def intake_enabled():
    if str(CENTER) not in sys.path:sys.path.insert(0,str(CENTER))
    from infra_incidents_sdk.legacy import enabled
    return enabled()


def report_recovery(service, observation, receipt):
    if str(CENTER) not in sys.path:sys.path.insert(0,str(CENTER))
    from infra_incidents_sdk.legacy import recovery
    return recovery(service,observation,receipt)
