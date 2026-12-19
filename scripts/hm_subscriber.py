"""Build the subscriber program the pipeline sends to a core, and read its answer."""
import json
from pathlib import Path

AGENT = Path(__file__).with_name("hm_webui_agent.py")


class SubscriberError(Exception):
    pass


def program(config):
    """The WebUI agent followed by one call of main(): sent on stdin, so no key or password reaches a command line."""
    return AGENT.read_text(encoding="utf-8") + "\n\nsys.exit(main(json.loads(%r)))\n" % json.dumps(config, sort_keys=True)


def parse(output):
    """The result the agent printed: the last line of its output that is a JSON object."""
    for line in reversed(output.strip().splitlines()):
        try:
            document = json.loads(line)
        except ValueError:
            continue
        if isinstance(document, dict):
            return document
    raise SubscriberError("the subscriber program printed no result")
