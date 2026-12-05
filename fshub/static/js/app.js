// Entrypoint wiring all fshub UI modules.

document.addEventListener('DOMContentLoaded', () => {
    initSharedModals();
    initExplorerTab();
    initScannerTab();
    initCleanupTab();
    initHashesTab();
    initOtherTabs();

    loadSnapshots();
    loadDevices();
});
