// The Clerk publishable key is public and safe to ship to the browser.
window.KICKS_CLERK_PUBLISHABLE_KEY = "pk_test_Z3JhbmQtcHVtYS02NTg1LmNsZXJrLmFjY291bnRzLmRldiQ";

window.KICKS_CLERK_READY = (async () => {
  const publishableKey = window.KICKS_CLERK_PUBLISHABLE_KEY;
  if (!publishableKey) return null;

  let clerkDomain;
  try {
    clerkDomain = atob(publishableKey.split("_")[2]).replace(/\$$/, "");
  } catch {
    throw new Error("The Clerk publishable key is not valid.");
  }
  if (!clerkDomain) throw new Error("The Clerk publishable key is not valid.");

  const addScript = (src, scriptOptions = {}) => new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = src;
    script.crossOrigin = "anonymous";
    if (scriptOptions.publishableKey) {
      script.setAttribute("data-clerk-publishable-key", scriptOptions.publishableKey);
    }
    script.onload = resolve;
    script.onerror = () => reject(new Error("Clerk could not be loaded."));
    document.head.appendChild(script);
  });

  await addScript(`https://${clerkDomain}/npm/@clerk/ui@1/dist/ui.browser.js`);
  await addScript(`https://${clerkDomain}/npm/@clerk/clerk-js@6/dist/clerk.browser.js`, { publishableKey });
  await window.Clerk.load({ ui: { ClerkUI: window.__internal_ClerkUICtor } });
  return window.Clerk;
})();

window.getKicksToken = async () => {
  try {
    const clerk = await window.KICKS_CLERK_READY;
    if (clerk?.session) return await clerk.session.getToken();
  } catch {
    // Existing page messaging handles Clerk loading and configuration errors.
  }
  return localStorage.getItem("kicks_customer_token");
};
