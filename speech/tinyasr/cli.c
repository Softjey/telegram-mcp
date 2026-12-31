/* One transcription per process: 16 kHz mono float32 PCM on stdin, JSON on stdout.
 * Usage: tinyasr-cli MODEL.tzf SILERO.onnx TINYLID.bin LANG|auto THREADS
 * The process exits afterwards, so an idle server holds no speech model in memory. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "tinyasr.h"
#include "tinylid.h"

#define RATE 16000
#define LID_SECONDS 60
#define CHUNK_SECONDS 10

static unsigned char *read_path(const char *path, size_t *len) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    unsigned char *data = NULL;
    long size = -1;
    if (fseek(f, 0, SEEK_END) == 0) size = ftell(f);
    if (size > 0 && fseek(f, 0, SEEK_SET) == 0 && (data = malloc((size_t)size))) {
        if (fread(data, 1, (size_t)size, f) == (size_t)size) {
            *len = (size_t)size;
        } else {
            free(data);
            data = NULL;
        }
    }
    fclose(f);
    return data;
}

static int fail(const char *what) {
    fprintf(stderr, "%s\n", what);
    return 1;
}

static int printed = 0;

static void drain(tinyasr_file *file) {
    const char *piece;
    while ((piece = tinyasr_file_next(file))) printf("%s%s", printed++ ? "," : "", piece);
}

int main(int argc, char **argv) {
    if (argc != 6) return fail("usage: tinyasr-cli MODEL VAD LID LANG|auto THREADS");
    char err[512] = "", lang[32] = "";
    /* Only the first minute is held, to detect the language; the rest is streamed. */
    float *pcm = malloc(sizeof(float) * RATE * LID_SECONDS);
    if (!pcm) return fail("out of memory");
    size_t n = fread(pcm, sizeof(float), RATE * LID_SECONDS, stdin);

    int threads = atoi(argv[5]);
    tinyasr_models *models = tinyasr_load_file(argv[1], argv[2], err, sizeof err);
    if (!models) return fail(err);
    tinyasr_set_threads(models, threads > 0 ? threads : 1);

    if (strcmp(argv[4], "auto") != 0) {
        snprintf(lang, sizeof lang, "%s", argv[4]);
    } else {
        char candidates[512] = "";
        for (uint32_t i = 0; i < tinyasr_lang_count(models); i++) {
            size_t used = strlen(candidates);
            snprintf(candidates + used, sizeof candidates - used, "%s%s", i ? "," : "",
                     tinyasr_lang(models, i));
        }
        size_t lid_len = 0, vad_len = 0;
        unsigned char *lid_data = read_path(argv[3], &lid_len);
        unsigned char *vad_data = read_path(argv[2], &vad_len);
        TinylidModel *lid = lid_data ? tinylid_load(lid_data, lid_len) : NULL;
        if (!lid || !vad_data || tinylid_set_vad(lid, vad_data, vad_len) != 0)
            return fail("cannot load the language model");
        int found = tinylid_detect(lid, pcm, n, candidates, lang, sizeof lang, NULL);
        tinylid_free(lid);
        free(lid_data);
        free(vad_data);
        if (found != 1) { /* no speech */
            puts("{\"language\":null,\"pieces\":[]}");
            return 0;
        }
    }

    tinyasr_file *file = tinyasr_file_new(models, lang, 0, err, sizeof err);
    if (!file) return fail(err);
    printf("{\"language\":\"%s\",\"pieces\":[", tinyasr_file_lang(file));
    while (n > 0) {
        for (size_t at = 0; at < n; at += RATE * CHUNK_SECONDS) {
            size_t left = n - at;
            tinyasr_file_push(file, pcm + at,
                              left < RATE * CHUNK_SECONDS ? left : RATE * CHUNK_SECONDS);
            drain(file);
        }
        n = fread(pcm, sizeof(float), RATE * CHUNK_SECONDS, stdin);
    }
    tinyasr_file_finish(file);
    drain(file);
    puts("]}");
    return fflush(stdout) == 0 ? 0 : 1;
}
