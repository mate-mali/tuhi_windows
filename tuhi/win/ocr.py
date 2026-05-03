#!/usr/bin/env python3
#
# tuhi/win/ocr.py — Handwriting OCR via Azure AI Vision (Read API).
#
# Requires an Azure AI Vision resource (formerly Cognitive Services Computer Vision).
# Create one at: https://portal.azure.com → Create resource → AI Vision
# Free tier (F0): 5000 transactions/month.
#
# Set your credentials in tuhi.yaml (ocr section) or as environment variables:
#   $env:AZURE_VISION_ENDPOINT = "https://<your-resource>.cognitiveservices.azure.com/"
#   $env:AZURE_VISION_KEY      = "<your-key>"
#

import logging
import os
import time
from pathlib import Path

logger = logging.getLogger('tuhi.win.ocr')

_MAX_RETRIES   = 3
_POLL_INTERVAL = 1.0   # seconds between Read operation status polls
_POLL_TIMEOUT  = 30.0  # maximum seconds to wait for a result


def transcribe(png_path: Path, endpoint: str = None, api_key: str = None) -> str:
    """
    Send *png_path* to Azure AI Vision Read API and return the transcribed text.

    Parameters
    ----------
    png_path:
        Path to the PNG file to transcribe.
    endpoint:
        Azure AI Vision endpoint URL, e.g.
        ``https://<resource>.cognitiveservices.azure.com/``.
        Falls back to the ``AZURE_VISION_ENDPOINT`` environment variable.
    api_key:
        Azure subscription key.
        Falls back to the ``AZURE_VISION_KEY`` environment variable.
    """
    try:
        from azure.cognitiveservices.vision.computervision import ComputerVisionClient
        from msrest.authentication import CognitiveServicesCredentials
    except ImportError:
        raise ImportError(
            'azure-cognitiveservices-vision-computervision is not installed.\n'
            'Run: pip install azure-cognitiveservices-vision-computervision msrest'
        )

    endpoint = endpoint or os.environ.get('AZURE_VISION_ENDPOINT', '')
    api_key  = api_key  or os.environ.get('AZURE_VISION_KEY', '')

    if not endpoint or not api_key:
        raise EnvironmentError(
            'Azure Vision credentials not found. Set azure_endpoint and '
            'azure_key in tuhi.yaml, or the AZURE_VISION_ENDPOINT / '
            'AZURE_VISION_KEY environment variables.\n'
            'Create a free resource at: https://portal.azure.com'
        )

    client = ComputerVisionClient(
        endpoint.rstrip('/'),
        CognitiveServicesCredentials(api_key),
    )

    last_exc: Exception | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            result = _read_image(client, png_path)
            break
        except Exception as exc:
            msg = str(exc)
            is_throttle = '429' in msg or 'rate' in msg.lower() or 'throttl' in msg.lower()
            if is_throttle and attempt < _MAX_RETRIES:
                delay = 30.0
                logger.warning(
                    f'OCR rate-limited (attempt {attempt}/{_MAX_RETRIES}). '
                    f'Retrying in {delay:.0f}s...'
                )
                time.sleep(delay)
                last_exc = exc
                continue
            logger.error(f'OCR failed for {png_path}: {exc}')
            raise
    else:
        raise last_exc

    if not result:
        logger.debug(f'{png_path}: no text detected')
        return ''
    return result


def _read_image(client, png_path: Path) -> str:
    """Submit a Read request and poll until complete. Returns the text."""
    from azure.cognitiveservices.vision.computervision.models import OperationStatusCodes

    with open(png_path, 'rb') as fh:
        response = client.read_in_stream(fh, raw=True)

    # Operation-Location header contains the URL with the operation ID
    operation_url = response.headers.get('Operation-Location', '')
    if not operation_url:
        raise RuntimeError('Azure Vision did not return an Operation-Location header')

    operation_id = operation_url.split('/')[-1]

    deadline = time.monotonic() + _POLL_TIMEOUT
    while time.monotonic() < deadline:
        result = client.get_read_result(operation_id)
        status = result.status

        if status == OperationStatusCodes.succeeded:
            lines = []
            for page in (result.analyze_result.read_results or []):
                for line in (page.lines or []):
                    lines.append(line.text)
            return '\n'.join(lines)

        if status == OperationStatusCodes.failed:
            raise RuntimeError(f'Azure Vision Read operation failed (id={operation_id})')

        time.sleep(_POLL_INTERVAL)

    raise TimeoutError(
        f'Azure Vision Read operation did not complete within {_POLL_TIMEOUT}s'
    )
