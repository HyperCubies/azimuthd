from contextlib import contextmanager
from pathlib import Path
import fcntl
from cortex.files import atomic_write_json

def write_json(path,value):
    atomic_write_json(path,value,sort_keys=True)

@contextmanager
def config_lock(path):
    path=Path(str(path)+'.lock');path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+') as stream:
        fcntl.flock(stream.fileno(),fcntl.LOCK_EX)
        try:yield
        finally:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)
