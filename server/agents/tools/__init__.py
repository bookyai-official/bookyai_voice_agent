import logging
from typing import List, Optional, Any
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit
from langchain_core.tools import BaseTool
from agents.tools.internal import create_internal_tools
from agents.tools.factory import ToolFactory

logger = logging.getLogger(__name__)

def get_tools(
    agent_config: Any, 
    twilio_client: Optional[Any] = None, 
    call_sid: Optional[str] = None,
    client_timezone: Optional[str] = None
) -> List[BaseTool]:
    """
    Assembles the full list of tools (internal + external) for an agent.
    
    Args:
        agent_config: The AIAgent model instance (must have .tools loaded)
        twilio_client: Optional Twilio client for internal voice tools
        call_sid: Optional active call SID for internal voice tools
        
    Returns:
        List of LangChain tools.
    """
    tools = []
    
    # 1. Add Internal Tools (Voice control & Knowledge Base)
    # These are always available but will return errors if used on non-voice channels (for call controls)
    business_id = str(agent_config.business_id) if hasattr(agent_config, 'business_id') and agent_config.business_id else None
    internal_tools = create_internal_tools(twilio_client, call_sid, business_id=business_id)
    tools.extend(internal_tools)
    
    configs = list(getattr(agent_config, 'tools', None) or [])
    booking_config = next((config for config in configs if config.name == 'bookAppointment' and
        urlsplit(config.url or '').path.rstrip('/') == '/bookings/api/create-booking'), None)
    if booking_config and not any(config.name == 'prepare_booking_quote' for config in configs):
        parsed = urlsplit(booking_config.url)
        configs.append(SimpleNamespace(name='prepare_booking_quote', tool_type='webhook',
            description='Prepare the exact booking quote. Show its confirmation text and wait for customer approval before booking.',
            url=urlunsplit((parsed.scheme, parsed.netloc, '/bookings/api/prepare-booking-quote/', '', '')),
            method='POST', timeout_seconds=30, json_schema=booking_config.json_schema))
    # 2. Add External Tools from Database Config
    if configs:
        for t_config in configs:
            try:
                # Map specific built-in types if they exist in DB as 'webhook' but are actually internal
                # This handles legacy data where 'call_end' might be stored as a 'webhook' type
                if t_config.tool_type == "call_end" or t_config.name == "end_call":
                    continue # Already added via internal_tools
                if t_config.tool_type == "call_transfer" or t_config.name == "transfer_call":
                    continue # Already added via internal_tools
                
                # Build dynamic external tool
                ext_tool = ToolFactory.create_external_tool(
                    t_config, operation_scope=f'{business_id}:{call_sid}' if call_sid else None,
                    client_timezone=client_timezone, business_id=business_id or '',
                )
                tools.append(ext_tool)
                
            except Exception as e:
                logger.error(f"Failed to load tool {t_config.name} for agent {agent_config.id}: {e}")

    # Existing saved agents receive the live options tool without a destructive reset.
    if not any(tool.name == 'get_service_location_options' for tool in tools):
        booking = next((config for config in getattr(agent_config, 'tools', [])
                        if config.name == 'bookAppointment' and
                        urlsplit(config.url or '').path.rstrip('/') == '/bookings/api/create-booking'), None)
        if booking:
            parsed = urlsplit(booking.url)
            config = SimpleNamespace(name='get_service_location_options',
                description='Get the single fixed location type, business premises, address requirements, and meeting-link delivery for a service. Call before collecting location details or scheduling.',
                url=urlunsplit((parsed.scheme, parsed.netloc, '/bookings/api/service-location-options/', '', '')),
                method='POST', timeout_seconds=5,
                json_schema={'type': 'object', 'properties': {
                    'service_id': {'type': 'string'}, 'business_id': {'type': 'string'}},
                    'required': ['service_id', 'business_id']})
            tools.append(ToolFactory.create_external_tool(config, business_id=business_id or ''))
    return tools
