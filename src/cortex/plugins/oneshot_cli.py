"""Keep aggregated commands and their established subcommand aliases in sync."""
import os
from pathlib import Path
import sys


def launch(command, programs):
    invoked = Path(sys.argv[0]).name
    args = sys.argv[1:]
    legacy = invoked.partition('-')[2] if not invoked.startswith('cortex-') else ''
    if legacy in programs:
        key = legacy
    elif not args or args[0] in {'--help', '-h'}:
        print(f'usage: {command} {{{",".join(programs)}}} ...\n\n'
              f'Use {command} SUBCOMMAND --help for arguments and output.')
        return 0
    else:
        key, *args = args
        if key not in programs:
            print(f'Unknown subcommand: {key}', file=sys.stderr)
            return 2
    target = programs[key]
    os.execv(sys.executable, [sys.executable, str(target), *args])
