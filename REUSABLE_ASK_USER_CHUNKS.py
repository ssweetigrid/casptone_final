"""
=============================================================================
REUSABLE ASK-USER TOOL — 6 self-contained chunks for any orchestrated-RLM repo.
=============================================================================

Copy whichever chunks you need. The ONLY dependency between chunks is:
  - Chunks 3+4+5 depend on Chunk 1 (clarify_io.py)
  - Chunk 2 is imported by Chunks 3+4
  - Chunk 5 (orchestrator integration) depends on Chunks 2+3+4

Every chunk file ends with "WHAT YOU MUST ADAPT" showing the parts you
MUST change for your target repo.

Files:
  chunk1_clarify_io.py        — The SINGLE robust ask_user_impl() function
  chunk2_constants.py         — CLARIFIER_ROLE + normalize helpers
  chunk3_generate_questions.py— Mini model call to generate ≤3 questions
  chunk4_gather_clarifications.py — Ties chunks 1+2+3: generate → ask → return Q&A
  chunk5_orchestrator.py      — How main() + run_pipeline() wire it all up
  chunk6_host_mcp.py          — (Optional) Expose ask_user as an MCP tool
=============================================================================
"""
