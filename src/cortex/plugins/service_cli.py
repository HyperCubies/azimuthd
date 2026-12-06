"""Argument parsing and HTTP dispatch shared by service clients."""
from functools import partial

from .client import Parser, download, get_result, payload, run, segment


def command(sub, name, help, fn, /, *args, **defaults):
    parser = sub.add_parser(name, help=help, description=help, argument_default=None)
    parser.set_defaults(invoke=partial(fn, *args, **defaults))
    return parser


def get(path, args, **params):
    return get_result(path, query={name: getattr(args, source) for name, source in params.items()})


def post(path, args, **params):
    return get_result(path, method='POST',
                      body=payload(args, {name: getattr(args, source) for name, source in params.items()}))


def fields(parser, *names):
    for name in names:
        parser.add_argument('--' + name.replace('_', '-'))
    return parser


def media(prefix, args):
    return download(prefix + segment(args.ref), args.output)


def add_media(sub, prefix):
    cmd = command(sub, 'media', 'Download an image by its returned reference', media, prefix)
    cmd.add_argument('ref')
    cmd.add_argument('-o', '--output', required=True)


def operation(root, args, *, fixed=None, prefix=None, **mapping):
    op = fixed or (prefix + args.kind if prefix else args.op)
    values = {key: getattr(args, attr) for key, attr in mapping.items()}
    path = root + '/v1/operations/' + segment(op)
    body = payload(args, values)
    return (download(path, args.output, method='POST', body=body)
            if getattr(args, 'output', None) else get_result(path, method='POST', body=body))


def main(tool, service):
    def invoke():
        parser = Parser(prog=tool, description='Return JSON results, or save binary output to the requested file.')
        mount, config = service
        root = '/' + mount
        sub = parser.add_subparsers(dest='action', required=True)
        command(sub, 'health', 'Inspect service readiness', get, root + '/health')
        config(sub, root)
        args = parser.parse_args()
        return args.invoke(args)
    return run(invoke)
