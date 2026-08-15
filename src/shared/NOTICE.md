# Third-party material

The [chat client](../chat/llm_client.py) is adapted from Michael Christen’s Project Euler LLM Benchmark, revision `1d344e7f9dce4b151c96f2a8d59cd74668dc4241`, under Apache 2.0. SUSI Brain uses its endpoint, task and response types with full message histories and asynchronous dispatch through the gateway’s connection pool.

The incremental SSE decoder in `http/sse.py` was adapted in the prepared SUSI
Brain project from Project Euler LLM Benchmark by Michael Christen. Its Apache
2.0 notice is retained in the source file.

The unchanged [vision-42.png](../chat/fixtures/vision-42.png) image and the calibration probe
ideas originate from Project Euler LLM Benchmark, commit
`f020b7df0a8e6208f03363915b19418c14a370a9`, by Michael Christen.

The Apache License 2.0 is included in `licenses/Apache-2.0.txt`.

The interface pages (`docs/*.html`) and Swagger customization
(`docs/swagger.css`) were originally adapted from the prepared
`susi_brain_ready` project's shared SUSI interface. Compute-specific rendering uses this project's
existing calibration and connection services. The per-endpoint grouping and
model-summary arrangement were inspired by `llm-lab/gateway/ollama-dashboard.html`;
no Ollama provisioning controls or browser-to-provider requests are included.

The design uses selected rules from the SUSI Builder workstation stylesheet
(`docs/css/webstation.css`) and its logo and favicon, distributed under
`licenses/SUSI-Builder-MIT.txt`. Geist and Barlow Condensed are distributed under
the SIL Open Font License in `licenses/OFL-Geist.txt` and
`licenses/OFL-Barlow-Condensed.txt`.
