"""Formula-only PNGs from the existing local KaTeX/Chromium environment."""
from cortex.paths import setting as deployment_setting
from cortex import paths
import asyncio
import json
import os
from pathlib import Path
import tempfile

from PIL import Image

from cortex_harness.login import stop_process
from .service import RenderError

DEFAULT_SERVICE_ROOT = deployment_setting('CORTEX_RENDER_SERVICE_ROOT', str(paths.service_tools() / 'shared-render-service'))
DEFAULT_RUNTIME = deployment_setting('CORTEX_PLAYWRIGHT_RUNTIME', str(paths.resolve_state_dir() / 'playwright'))
RENDER_SLOTS = asyncio.Semaphore(2)


async def render_job(config, script, request, validate, *, max_pixels=2400 * 1600,
                     group_by_index=False):
    """Run a bounded local renderer with the same isolation and PNG checks."""
    runtime = config.get('formula_runtime', {})
    paths = {
        'node': runtime.get('node', DEFAULT_RUNTIME + '/node'),
        'chromium': runtime.get('chromium', DEFAULT_RUNTIME + '/chromium'),
        'playwright_entrypoint': runtime.get('playwright_entrypoint', DEFAULT_RUNTIME + '/playwright-mcp.js'),
        'service_root': runtime.get('service_root', DEFAULT_SERVICE_ROOT),
    }
    if any(not Path(path).is_absolute() or not Path(path).exists() for path in paths.values()):
        raise RenderError('formula_runtime_unavailable')
    async with RENDER_SLOTS:
        with tempfile.TemporaryDirectory(prefix='slack-formulas-') as temporary:
            root = Path(temporary)
            request = {**request, **{k: v for k, v in paths.items() if k != 'node'},
                       'output_dir': temporary, 'max_pixels': max_pixels}
            input_path = root / 'input.json'
            input_path.write_text(json.dumps(request, ensure_ascii=False))
            process = await asyncio.create_subprocess_exec(
                paths['node'], str(Path(__file__).with_name(script)), str(input_path),
                cwd=temporary, env={'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': temporary},
                start_new_session=True, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                timeout = float(runtime.get('timeout_seconds', os.environ.get('CORTEX_RENDER_TIMEOUT', 30)))
                output, _ = await asyncio.wait_for(process.communicate(), timeout)
            except BaseException:
                await stop_process(process)
                raise
            if len(output) > 256 * 1024:
                raise RenderError('invalid_formula_manifest')
            try:
                result = json.loads(output)
            except ValueError:
                raise RenderError('invalid_formula_manifest') from None
            if result.get('error'):
                raise RenderError(result['error'])
            images = result.get('images', [])
            if process.returncode or result.get('overflow_checked') is not True:
                raise RenderError('unverified_render')
            validate(result)
            pages = []
            for entry in images:
                raw = (root / entry['name']).read_bytes()
                if len(raw) > 8 * 1024 * 1024:
                    raise RenderError('formula_image_too_large')
                with Image.open(root / entry['name']) as picture:
                    width, height = picture.size
                    # Chromium rounds fractional element bounds at the screenshot boundary.
                    if (picture.format != 'PNG' or width < 1 or height < 1 or width * height > max_pixels
                            or abs(width - entry['width']) > 2 or abs(height - entry['height']) > 2):
                        raise RenderError('invalid_formula_png')
                    picture.verify()
                pages.append((raw, width, height))
            if group_by_index:
                groups = [[] for _ in request['paragraphs']]
                for entry, page in zip(images, pages):
                    groups[entry['index']].append(page)
                # Keep the established single-PNG result for ordinary assets.
                return [group[0] if len(group) == 1 else group for group in groups]
            return pages


async def render_formulas(config, formulas):
    if not 1 <= len(formulas) <= 20:
        raise RenderError('formula_limit')

    def validate(result):
        images = result.get('images', [])
        if (result.get('renderer') != 'formula' or result.get('version') != 2
                or result.get('math_preserved') is not True or len(images) != len(formulas)):
            raise RenderError('unverified_formula')
        for index, entry in enumerate(images):
            if (entry.get('index') != index or entry.get('name') != f'formula-{index + 1}.png'):
                raise RenderError('unverified_formula')

    return await render_job(config, 'formula_renderer.js',
        {'formulas': [{'latex': f.latex, 'display': f.display} for f in formulas]}, validate,
        max_pixels=2400 * 1600)
