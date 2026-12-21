"""Submit only proofs returned by the conversation for the requested operations."""


def selected_proofs(view, *keys):
    proofs = {
        tool["key"]: tool["selection_proof"]
        for account in view["operation_accounts"]
        for tool in account["tools"]
        if tool["selection_proof"]
    }
    return {key: proofs[key] for key in keys}
