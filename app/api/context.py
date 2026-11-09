"""Per-request resources are owner-scoped; legacy memory exists only in unit tests."""

def store(request):
    return getattr(request.state, "store", request.app.state.store)


def sessions(request):
    return getattr(request.state, "sessions", request.app.state.agent_sessions)


def generator(request):
    return getattr(request.state, "generator", request.app.state.resume_generator)
