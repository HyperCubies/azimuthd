"""Advertise optional calibration CLI and native typed control."""
import shlex

from cortex.contracts import CalibrationCommand
from cortex.plugin_registry import Plugin

from . import cli, im_flow


def calibration_hint(setup):
    opt = '--config ' + shlex.quote(str(setup.data / 'config.json'))
    setup.next_steps.append(f'Optional: azimuthctl calibrate {opt}')


PLUGIN = Plugin(
    cli=cli.register, initialize=calibration_hint, controls={CalibrationCommand: im_flow.control},
    hooks={'calibration_allowed': im_flow.calibration_allowed, 'calibration_has_draft': im_flow.has_draft},
)
