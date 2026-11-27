import asyncio
import requests

# a server that accepts the connection but never answers would otherwise block the caller forever
_default_timeout: int = 30

async def arequest_post(*args, **kwargs) -> requests.Response:
    kwargs.setdefault('timeout', _default_timeout)
    return await asyncio.to_thread(requests.post, *args, **kwargs)
    
async def arequest_get(*args, **kwargs) -> requests.Response:
    kwargs.setdefault('timeout', _default_timeout)
    return await asyncio.to_thread(requests.get, *args, **kwargs)