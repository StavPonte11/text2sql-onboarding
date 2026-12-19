# Agent package
from core.query_source import set_query_source

# Every query this process sends to Trino is recorded there with source = "jarvis", which tells the agent's
# queries apart from people's and other applications'. The SQL itself is not changed.
QUERY_SOURCE = "jarvis"
set_query_source(QUERY_SOURCE)
