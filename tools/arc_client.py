"""Small transport-neutral Nexus example. No model calls, writes or path arguments."""


class Client:
    def __init__(self, send, scope):
        self.send = send
        self.scope = scope

    def call(self, op, **fields):
        request = {**fields, "op": op, "scope": self.scope, "version": 1}
        response = self.send(request)
        if (response["scope"] != self.scope or response["version"] != 1
                or response["untrusted"] is not True or response["model_disclosure"] is not False):
            raise ValueError("unexpected retrieval response")
        return response

    def compare(self, designations):
        # Keep conflicting editions, missing evidence and truncation visible.
        evidence = {}
        for spec in designations:
            hits = self.call("search", identifiers=[spec], limit=4, max_bytes=16384)
            evidence[spec] = hits
            for item in hits["results"]:
                item["citation"] = self.call("source", ref=item["ref"])
                if item["neighbors"]:
                    item["context"] = self.call("expand", ref=item["ref"], radius=1,
                                                max_bytes=4096)
        return evidence
