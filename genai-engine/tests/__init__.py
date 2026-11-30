import os
import sys

# litellm downloads its model list when it is first imported, and a test that states what a
# model supports then changes with it. Keep the tests on the list bundled with the locked
# litellm. Set here because this module runs before anything imports litellm.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

sys.path.insert(
    0,
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")),
)
