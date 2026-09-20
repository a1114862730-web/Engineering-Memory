"""Synthetic healthy generation admission for downstream MCP tests only."""


def install_converged_generation_admission(monkeypatch=None):
    from console_runtime import generation_convergence as generations
    from console_runtime import installation

    def patch(target, name, value):
        if monkeypatch is None:
            setattr(target, name, value)
        else:
            monkeypatch.setattr(target, name, value)

    role_paths = (
        "console/console_runtime/installation.py",
        "console/console_runtime/server.py",
        "console/console_runtime/resident.py",
        "console/console_runtime/tunnel_resident.py",
    )
    contract = generations.build_artifact_contract(
        source={
            "repository": "Engineering-Memory",
            "commit": "a" * 40,
            "tree": "b" * 40,
        },
        files=[
            {"path": path, "sha256": "%064x" % (index + 1), "size": 10}
            for index, path in enumerate(role_paths)
        ],
        application_identity={
            "identity_version": "EMH_APPLICATION_SUBTREE_IDENTITY_V1",
            "file_count": 4,
            "subtree_sha256": "c" * 64,
        },
    )
    selected_manifest = "d" * 64
    active = {
        "artifact_contract": contract,
        "runtime_manifest_sha256": selected_manifest,
    }
    exact_attestation = {
        "status": "ATTESTED",
        "protocol": generations.INGRESS_PROTOCOL,
        "carrier_generation": contract["generation_id"],
        "runtime_manifest_sha256": selected_manifest,
        "source_commit": contract["source"]["commit"],
        "source_tree": contract["source"]["tree"],
        "application_identity_sha256":
            contract["application_identity_sha256"],
    }
    original_installation = installation.Installation

    class ConvergedInstallation:
        def __new__(cls, *args, **kwargs):
            if kwargs.get("scheduler") is not None:
                return original_installation(*args, **kwargs)
            return object.__new__(cls)

        def read(self):
            return {
                "version": installation.VERSION_V2,
                "current": {
                    "artifact": {
                        "archive_sha256": "e" * 64,
                        "manifest_sha256": selected_manifest,
                    }
                },
                "guard": {
                    "mode": "V2_WRITABLE",
                    "generation": {"artifact_contract": contract},
                },
            }

        def production_generation_status(self, record=None):
            return {"status": "CONVERGED", "reason_code": None}

    patch(generations, "runtime_contract", lambda: active)
    patch(
        generations, "attestation_from_headers", lambda headers: exact_attestation)
    patch(installation, "Installation", ConvergedInstallation)
