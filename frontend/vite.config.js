import { cpSync, mkdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";
import { createLogger, defineConfig } from "vite";

const root = fileURLToPath(new URL(".", import.meta.url));
const logger = createLogger();
const warn = logger.warn;

logger.warn = (message, options) => {
  if (
    typeof message === "string" &&
    message.includes('<script src="../js/') &&
    message.includes('can\'t be bundled without type="module" attribute')
  ) {
    return;
  }

  warn.call(logger, message, options);
};

export default defineConfig({
  customLogger: logger,
  publicDir: false,
  plugins: [
    {
      name: "copy-classic-scripts",
      closeBundle() {
        mkdirSync(resolve(root, "dist/src"), { recursive: true });
        cpSync(resolve(root, "src/js"), resolve(root, "dist/src/js"), {
          recursive: true,
        });
      },
    },
  ],
  build: {
    rollupOptions: {
      input: {
        main: resolve(root, "index.html"),
        login: resolve(root, "src/pages/login.html"),
        superAdmin: resolve(root, "src/pages/super-admin.html"),
        admin: resolve(root, "src/pages/admin.html"),
        teacher: resolve(root, "src/pages/teacher.html"),
        invigilator: resolve(root, "src/pages/invigilator.html"),
        parent: resolve(root, "src/pages/parent.html"),
        adminLive: resolve(root, "src/pages/admin-live.html"),
        exam: resolve(root, "src/pages/exam.html"),
        studentExam: resolve(root, "src/pages/student-exam.html"),
        studentDashboard: resolve(root, "src/pages/student-dashboard.html"),
        mcqExam: resolve(root, "src/pages/mcq-exam.html"),
      },
    },
  },
});

