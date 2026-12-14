import { describe, expect, it } from "vitest";
import { ApiError } from "@/features/api/client";
import {
  failureFromError,
  failureFromExport,
  type DriveExport,
} from "./useDriveSave";

const exp = (overrides: Partial<DriveExport>): DriveExport => ({
  id: "e1",
  file_id: "f1",
  status: "pending",
  error: "",
  drive_url: null,
  ...overrides,
});

describe("failureFromExport", () => {
  it.each(["pending", "uploading", "uploaded", "done"] as const)(
    "is no failure while %s",
    (status) => {
      expect(failureFromExport(exp({ status }))).toBeNull();
    },
  );

  it("tells a refusal by Drive from another failure", () => {
    expect(
      failureFromExport(exp({ status: "failed", error: "rejected" })),
    ).toBe("rejected");
    expect(
      failureFromExport(exp({ status: "failed", error: "upload_failed" })),
    ).toBe("error");
  });
});

describe("failureFromError", () => {
  it("asks to sign in again on drive_reauth", () => {
    const error = new ApiError("x", 403, { reason: "drive_reauth" });
    expect(failureFromError(error)).toBe("reauth");
  });

  it("asks to open Drive when Drive refuses the account", () => {
    const error = new ApiError("x", 409, { reason: "drive_account_refused" });
    expect(failureFromError(error)).toBe("account_refused");
  });

  it("reports a file that Drive refuses", () => {
    const error = new ApiError("x", 409, { reason: "drive_rejected" });
    expect(failureFromError(error)).toBe("rejected");
  });

  it("reports any other error", () => {
    expect(failureFromError(new ApiError("x", 502, {}))).toBe("error");
    expect(failureFromError(new Error("network"))).toBe("error");
  });
});
