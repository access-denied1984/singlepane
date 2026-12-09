// The stories render the page's own screens from `singlepane/web`; its files are served as they are (no bundling of the product page).
export default {
  framework: "@storybook/html-vite",
  stories: ["../*.stories.js"],
  staticDirs: ["../../singlepane/web", "../public"],
};
