"""Fetch fresh business facts and niche instructions instead of saved catalog snapshots."""
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit
import logging
import httpx


logger = logging.getLogger(__name__)


class AgentContextUnavailable(RuntimeError):
    """Live business facts could not be loaded; do not use stale catalog data."""

    status_code = 503


async def live_agent_context(agent):
    configs = list(getattr(agent, 'tools', None) or [])
    booking = next((tool for tool in configs if tool.name == 'bookAppointment' and
        urlsplit(tool.url or '').path.rstrip('/') == '/bookings/api/create-booking'), None)
    if not booking:
        return agent.get_compiled_prompt(), configs
    parsed = urlsplit(booking.url)
    url = urlunsplit((parsed.scheme, parsed.netloc, '/bookings/api/agent-context/', '', ''))
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(url, json={'business_id': str(agent.business_id), 'agent_id': agent.id})
            response.raise_for_status()
            body = response.json()
        if (not isinstance(body, dict) or body.get('status') != 'success'
                or not isinstance(body.get('system_prompt'), str)
                or not isinstance(body.get('tools'), list)):
            raise ValueError('Invalid business agent context response.')
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning(
            'Live agent context failed: agent_id=%s host=%s path=%s error=%s status=%s',
            agent.id, parsed.hostname, '/bookings/api/agent-context/', type(exc).__name__,
            exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None,
        )
        raise AgentContextUnavailable(
            'Business information is temporarily unavailable. Please try again shortly.'
        ) from exc
    definitions = {tool['name']: tool for tool in body['tools']}
    current = []
    for tool in configs:
        definition = definitions.get(tool.name)
        if definition and urlsplit(tool.url or '').path.rstrip('/') == urlsplit(definition['url']).path.rstrip('/'):
            values = {field: getattr(tool, field, None) for field in
                ('name', 'description', 'tool_type', 'url', 'method', 'timeout_seconds', 'json_schema')}
            values.update(description=definition['description'], json_schema=definition['json_schema'])
            current.append(SimpleNamespace(**values))
        else:
            current.append(tool)
    return body['system_prompt'], current
