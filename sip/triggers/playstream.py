from endpoints import StandbySourceChain, endpoint_pcm_to_ulaw, multicast_rtp_clean_source_list
from sip.rtp import RTPSession


trigger_name = "playstream"


def handle(arg, sender=""):
    source_kind, separator, source_value = str(arg or "").partition(":")
    if not separator:
        raise ValueError("The Play Stream trigger has no configured source.")
    if source_kind == "linein":
        sources = multicast_rtp_clean_source_list([{"kind": "linein", "input_id": source_value}])
    elif source_kind == "network":
        sources = multicast_rtp_clean_source_list([source_value])
    else:
        raise ValueError("The Play Stream trigger source is invalid.")
    if not sources:
        raise ValueError("The Play Stream trigger has no available audio source.")
    source_chain = StandbySourceChain(sources)

    def frames():
        while True:
            yield endpoint_pcm_to_ulaw(source_chain.next_frame())

    class PlayStreamSession(RTPSession):
        def stop(self):
            source_chain.stop()
            super().stop()

    return {
        "session_class": PlayStreamSession,
        "generator": frames(),
        "on_start": source_chain.start,
    }
