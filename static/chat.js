document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-copy-code]");
    if (!button) return;
    const code = button.closest(".code-block").querySelector("code");
    try {
        await navigator.clipboard.writeText(code.textContent);
        button.textContent = "복사됨";
    } catch {
        button.textContent = "직접 선택해 복사";
    }
    window.setTimeout(() => { button.textContent = "복사"; }, 1800);
});
