import sys,json,os
sys.path[:0]=['.','console']
import inspect
from runtime.engine import JournalEngine
from console_runtime.orchestrator import OrchestratorGateway
print('APPEND', inspect.signature(JournalEngine.append_event))
print('GW_INIT', inspect.signature(OrchestratorGateway.__init__))
