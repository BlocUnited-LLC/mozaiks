async def dispatch_saved_worker(name, config):
    from types import SimpleNamespace as N
    from mozaiksai.core.adapters import ag2_agent_runner as runner
    from mozaiksai.control_plane.implementations import scope_proposer as scope
    from mozaiksai.control_plane.implementations import structured_coding_provider as coding

    class Owner:
     _agent_runner=runner.AG2StructuredAgentRunner()
     provider_id='fixture'
     def _load_config(self):return config
     def _load_pack(self):return N(checkpoint_by_event=lambda _:N(prompt_id='fixture'))
     async def _load_control_plane_context(self,*a,**kw):return {}
     def _load_system_prompt(self):return 'Synthetic'
     def _build_user_prompt(self,**kw):return 'Synthetic'
     def _normalize_proposal(self,p):return p
     async def _apply_available_path_policy(self,proposal,**kw):return proposal
     def _apply_scope_policy(self,p):return p
     def _materialize_plan(self,request,plan):return plan
    owner=Owner()
    req=N(app_id='fixture',user_id='fixture',artifact_app_id='target',usage_context=None,refinement_model='openai',run_build_binding=None)
    if name == "ScopeProposer":
        result = await scope.ArtifactScopeProposer.propose(
            owner, refinement_request=req,
            routing_decision=N(change_intent=N(branding_intent=None)),
        )
        return result.resolution == "scoped_files"
    assert name == "CodingWorker"
    result = await coding.StructuredOutputCodingProvider.execute(owner, req)
    if result.status != "completed":
        raise AssertionError(result.error)
    return result.status == "completed"
