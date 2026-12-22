from python_core_utils import setup_logging
from agent.config import settings
from agent.mcp_server import mcp
from agent.row_security import enable_from_settings

# Set up logging with correlation ID
setup_logging()
enable_from_settings(settings)  # raises when row security is wanted but not configured

app = mcp.streamable_http_app()
