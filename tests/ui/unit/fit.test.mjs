// 消息流里缩略图先占好的框（按记录里的宽高）、链接缩略图地址里的令牌
import {test} from "node:test";
import assert from "node:assert/strict";
import {fitImage, fitSticker, thumbToken} from "../../../web/js/fit.js";

test("fitImage：横图长边 220，短边按比例", () => assert.deepEqual(fitImage(300, 200), {width: 220, height: 147, crop: false}));
test("fitImage：竖图长边 220，短边按比例", () => assert.deepEqual(fitImage(200, 300), {width: 147, height: 220, crop: false}));
test("fitImage：特别细长的竖图，短边抬到 60、要裁", () => assert.deepEqual(fitImage(40, 1200), {width: 60, height: 220, crop: true}));
test("fitImage：特别细长的横图，短边抬到 60、要裁", () => assert.deepEqual(fitImage(1200, 40), {width: 220, height: 60, crop: true}));
test("fitImage：正方形 220×220", () => assert.deepEqual(fitImage(120, 120), {width: 220, height: 220, crop: false}));

test("fitSticker：大的等比缩进 132×120", () => assert.deepEqual(fitSticker(240, 240), {width: 120, height: 120}));
test("fitSticker：小的不放大", () => assert.deepEqual(fitSticker(60, 60), {width: 60, height: 60}));
test("fitSticker：宽的按 132 缩", () => assert.deepEqual(fitSticker(264, 120), {width: 132, height: 60}));

test("thumbToken：网址的 UTF-8 base64url，去掉 =", () => {
  for (const url of ["https://mmbiz.qpic.cn/a?b=1", "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0", "https://p.qpic.cn/x?名=值&y=~>?"]) {
    assert.equal(thumbToken(url), Buffer.from(url).toString("base64url"));
  }
  assert.doesNotMatch(thumbToken("https://mmbiz.qpic.cn/a?b=1"), /[=+/]/);
});
