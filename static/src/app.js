import { mountChat } from "./workflows/chat/index.js";

const viewport = window.visualViewport;
if (viewport) {
  const root = document.documentElement;
  const updateViewport = () => {
    if (viewport.scale === 1) {
      root.style.setProperty("--viewport-height", `${viewport.height}px`);
      root.style.setProperty("--viewport-top", `${viewport.offsetTop}px`);
    } else {
      root.style.removeProperty("--viewport-height");
      root.style.removeProperty("--viewport-top");
    }
  };
  viewport.addEventListener("resize", updateViewport);
  viewport.addEventListener("scroll", updateViewport);
  updateViewport();
}

mountChat(document.querySelector("#chat"));
