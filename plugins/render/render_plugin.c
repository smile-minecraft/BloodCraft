/*
 * libmcbot_render: the optional Tier 2 headless 3D renderer.
 *
 * This file implements the plugin half of the ABI in ffi-thin/include/
 * mcbot_render_plugin.h. A render works in three steps, all on this side of
 * the boundary:
 *
 *   1. describe - the caller fills a scene (voxel grid, camera, entity
 *      boxes, particles, signs) through the scene_* calls;
 *   2. mesh - greedy meshing merges coplanar faces of one material, and
 *      everything else (boxes, billboards, sign boards) is also turned into
 *      quads, with the clean-room texture colour and baked light per quad;
 *   3. submit - a Vulkan compute shader (bytecode embedded from
 *      render_shader.h, no runtime compiler) traces one ray per pixel over
 *      those quads and writes RGBA8, which the loader hands back.
 *
 * No Vulkan device (no loader, no ICD, no queue) is NOT an error to hide:
 * the plugin answers MCBOT_RENDER_NO_VULKAN_DEVICE and leaves the caller to
 * fall back to its own CPU renderer. It never renders on the CPU while
 * claiming a GPU path.
 */

#include "mcbot_render_plugin.h"

#include "greedy_mesh.h"
#include "render_shader.h"
#include "sign_text.h"
#include "textures.h"
#include "vulkan_core.h"

#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(__APPLE__)
#define _GNU_SOURCE
#endif

/* ── scene state ─────────────────────────────────────────────────────── */

typedef struct Camera {
    double o[3];
    double f[3];
    double r[3];
    double u[3];
    double tan_x;
    double tan_y;
} Camera;

typedef struct Entity {
    uint32_t id;
    double min[3];
    double max[3];
} Entity;

typedef struct Particle {
    double p[3];
} Particle;

typedef struct Sign {
    double centre[3];
    char text[MCBOT_RENDER_MAX_TEXT_BYTES + 1];
    uint32_t len;
} Sign;

typedef struct Scene {
    int have_camera;
    Camera camera;

    McbotRenderGrid grid;

    Entity entities[MCBOT_RENDER_MAX_ENTITIES];
    uint32_t entity_count;

    Particle particles[MCBOT_RENDER_MAX_PARTICLES];
    uint32_t particle_count;

    Sign signs[MCBOT_RENDER_MAX_SIGNS];
    uint32_t sign_count;
} Scene;

static Scene g_scene;

/* ── the plugin contract (query half) ────────────────────────────────── */

/* The descriptor the loader dlsym()s. Every capability the plugin has. */
static const McRenderPlugin kPlugin;

/* ── Vulkan device state, created lazily on first render ─────────────── */

typedef struct Device {
    int ready; /* 1 after a successful init, -1 after a refusal */
    void *loader;
    PFN_vkGetInstanceProcAddr get_instance_proc;
    PFN_vkCreateInstance create_instance;
    PFN_vkDestroyInstance destroy_instance;
    PFN_vkEnumeratePhysicalDevices enumerate_physical_devices;
    PFN_vkGetPhysicalDeviceProperties get_physical_device_properties;
    PFN_vkGetPhysicalDeviceQueueFamilyProperties get_queue_family_properties;
    PFN_vkGetPhysicalDeviceMemoryProperties get_physical_device_memory_properties;
    PFN_vkCreateDevice create_device;
    PFN_vkDestroyDevice destroy_device;
    PFN_vkGetDeviceQueue get_device_queue;

    VkInstance instance;
    VkPhysicalDevice physical;
    VkDevice device;
    VkQueue queue;
    uint32_t queue_family;
    char device_name[MCBOT_RENDER_MAX_DEVICE_BYTES + 1];
} Device;

static Device g_device;

/* The function table for device-level calls. */
typedef struct DeviceFns {
    PFN_vkCreateCommandPool create_command_pool;
    PFN_vkDestroyCommandPool destroy_command_pool;
    PFN_vkAllocateCommandBuffers allocate_command_buffers;
    PFN_vkFreeCommandBuffers free_command_buffers;
    PFN_vkBeginCommandBuffer begin_command_buffer;
    PFN_vkEndCommandBuffer end_command_buffer;
    PFN_vkCmdBindPipeline cmd_bind_pipeline;
    PFN_vkCmdBindDescriptorSets cmd_bind_descriptor_sets;
    PFN_vkCmdDispatch cmd_dispatch;
    PFN_vkCmdPipelineBarrier cmd_pipeline_barrier;
    PFN_vkQueueSubmit queue_submit;
    PFN_vkQueueWaitIdle queue_wait_idle;
    PFN_vkCreateBuffer create_buffer;
    PFN_vkDestroyBuffer destroy_buffer;
    PFN_vkAllocateMemory allocate_memory;
    PFN_vkFreeMemory free_memory;
    PFN_vkBindBufferMemory bind_buffer_memory;
    PFN_vkGetBufferMemoryRequirements get_buffer_memory_requirements;
    PFN_vkMapMemory map_memory;
    PFN_vkUnmapMemory unmap_memory;
    PFN_vkCreateShaderModule create_shader_module;
    PFN_vkDestroyShaderModule destroy_shader_module;
    PFN_vkCreateDescriptorSetLayout create_descriptor_set_layout;
    PFN_vkDestroyDescriptorSetLayout destroy_descriptor_set_layout;
    PFN_vkCreatePipelineLayout create_pipeline_layout;
    PFN_vkDestroyPipelineLayout destroy_pipeline_layout;
    PFN_vkCreateComputePipelines create_compute_pipelines;
    PFN_vkDestroyPipeline destroy_pipeline;
    PFN_vkCreateDescriptorPool create_descriptor_pool;
    PFN_vkDestroyDescriptorPool destroy_descriptor_pool;
    PFN_vkAllocateDescriptorSets allocate_descriptor_sets;
    PFN_vkUpdateDescriptorSets update_descriptor_sets;
    PFN_vkCreateFence create_fence;
    PFN_vkDestroyFence destroy_fence;
    PFN_vkWaitForFences wait_for_fences;
    PFN_vkResetFences reset_fences;
    PFN_vkGetDeviceProcAddr get_device_proc;
} DeviceFns;

static DeviceFns device_fns(void) {
    DeviceFns f;
    f.get_device_proc = (PFN_vkGetDeviceProcAddr)g_device.get_instance_proc(g_device.instance,
                                                                             "vkGetDeviceProcAddr");
#define RESOLVE(field, name)                                                                    \
    f.field = (PFN_vk##name)f.get_device_proc(g_device.device, "vk" #name)
    RESOLVE(create_command_pool, CreateCommandPool);
    RESOLVE(destroy_command_pool, DestroyCommandPool);
    RESOLVE(allocate_command_buffers, AllocateCommandBuffers);
    RESOLVE(free_command_buffers, FreeCommandBuffers);
    RESOLVE(begin_command_buffer, BeginCommandBuffer);
    RESOLVE(end_command_buffer, EndCommandBuffer);
    RESOLVE(cmd_bind_pipeline, CmdBindPipeline);
    RESOLVE(cmd_bind_descriptor_sets, CmdBindDescriptorSets);
    RESOLVE(cmd_dispatch, CmdDispatch);
    RESOLVE(cmd_pipeline_barrier, CmdPipelineBarrier);
    RESOLVE(queue_submit, QueueSubmit);
    RESOLVE(queue_wait_idle, QueueWaitIdle);
    RESOLVE(create_buffer, CreateBuffer);
    RESOLVE(destroy_buffer, DestroyBuffer);
    RESOLVE(allocate_memory, AllocateMemory);
    RESOLVE(free_memory, FreeMemory);
    RESOLVE(bind_buffer_memory, BindBufferMemory);
    RESOLVE(get_buffer_memory_requirements, GetBufferMemoryRequirements);
    RESOLVE(map_memory, MapMemory);
    RESOLVE(unmap_memory, UnmapMemory);
    RESOLVE(create_shader_module, CreateShaderModule);
    RESOLVE(destroy_shader_module, DestroyShaderModule);
    RESOLVE(create_descriptor_set_layout, CreateDescriptorSetLayout);
    RESOLVE(destroy_descriptor_set_layout, DestroyDescriptorSetLayout);
    RESOLVE(create_pipeline_layout, CreatePipelineLayout);
    RESOLVE(destroy_pipeline_layout, DestroyPipelineLayout);
    RESOLVE(create_compute_pipelines, CreateComputePipelines);
    RESOLVE(destroy_pipeline, DestroyPipeline);
    RESOLVE(create_descriptor_pool, CreateDescriptorPool);
    RESOLVE(destroy_descriptor_pool, DestroyDescriptorPool);
    RESOLVE(allocate_descriptor_sets, AllocateDescriptorSets);
    RESOLVE(update_descriptor_sets, UpdateDescriptorSets);
    RESOLVE(create_fence, CreateFence);
    RESOLVE(destroy_fence, DestroyFence);
    RESOLVE(wait_for_fences, WaitForFences);
    RESOLVE(reset_fences, ResetFences);
#undef RESOLVE
    return f;
}


/* Opens the Vulkan loader and the first device with a compute queue.
 * Answers MCBOT_RENDER_OK, or why not: without a loader or device this is
 * MCBOT_RENDER_NO_VULKAN_DEVICE, never a crash. */
static int32_t device_init(void) {
    if (g_device.ready == 1) {
        return MCBOT_RENDER_OK;
    }
    if (g_device.ready == -1) {
        return MCBOT_RENDER_NO_VULKAN_DEVICE;
    }
    void *loader = dlopen("libvulkan.so.1", RTLD_NOW | RTLD_LOCAL);
    if (loader == NULL) {
        loader = dlopen("libvulkan.1.dylib", RTLD_NOW | RTLD_LOCAL);
    }
    if (loader == NULL) {
        loader = dlopen("libvulkan.so", RTLD_NOW | RTLD_LOCAL);
    }
    if (loader == NULL) {
        g_device.ready = -1;
        return MCBOT_RENDER_NO_VULKAN_DEVICE;
    }
    g_device.loader = loader;
    g_device.get_instance_proc =
        (PFN_vkGetInstanceProcAddr)dlsym(loader, "vkGetInstanceProcAddr");
    if (g_device.get_instance_proc == NULL) {
        dlclose(g_device.loader);
        g_device.loader = NULL;
        g_device.ready = -1;
        return MCBOT_RENDER_NO_VULKAN_DEVICE;
    }

    VkApplicationInfo app;
    memset(&app, 0, sizeof(app));
    app.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app.pApplicationName = "mcbot-render";
    app.applicationVersion = 1;
    app.pEngineName = "mcbot";
    app.engineVersion = 1;
    app.apiVersion = (1u << 22); /* Vulkan 1.0.0 packed */

    VkInstanceCreateInfo create;
    memset(&create, 0, sizeof(create));
    create.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    create.pApplicationInfo = &app;

    g_device.create_instance =
        (PFN_vkCreateInstance)g_device.get_instance_proc(VK_NULL_HANDLE, "vkCreateInstance");
    if (g_device.create_instance == NULL ||
        g_device.create_instance(&create, NULL, &g_device.instance) != VK_SUCCESS) {
        dlclose(g_device.loader);
        g_device.loader = NULL;
        g_device.ready = -1;
        return MCBOT_RENDER_NO_VULKAN_DEVICE;
    }

#define INSTANCE_PROC(field, name)                                                              \
    g_device.field = (PFN_vk##name)g_device.get_instance_proc(g_device.instance, "vk" #name)
    INSTANCE_PROC(destroy_instance, DestroyInstance);
    INSTANCE_PROC(enumerate_physical_devices, EnumeratePhysicalDevices);
    INSTANCE_PROC(get_physical_device_properties, GetPhysicalDeviceProperties);
    INSTANCE_PROC(get_queue_family_properties, GetPhysicalDeviceQueueFamilyProperties);
    INSTANCE_PROC(get_physical_device_memory_properties, GetPhysicalDeviceMemoryProperties);
    INSTANCE_PROC(create_device, CreateDevice);
    INSTANCE_PROC(destroy_device, DestroyDevice);
    INSTANCE_PROC(get_device_queue, GetDeviceQueue);
#undef INSTANCE_PROC

    uint32_t count = 0;
    if (g_device.enumerate_physical_devices == NULL ||
        g_device.enumerate_physical_devices(g_device.instance, &count, NULL) != VK_SUCCESS ||
        count == 0u) {
        if (g_device.destroy_instance != NULL) {
            g_device.destroy_instance(g_device.instance, NULL);
        }
        g_device.instance = VK_NULL_HANDLE;
        dlclose(g_device.loader);
        g_device.loader = NULL;
        g_device.ready = -1;
        return MCBOT_RENDER_NO_VULKAN_DEVICE;
    }
    VkPhysicalDevice *devices = (VkPhysicalDevice *)malloc(count * sizeof(VkPhysicalDevice));
    if (devices == NULL || g_device.enumerate_physical_devices(g_device.instance, &count, devices) !=
                               VK_SUCCESS) {
        free(devices);
        if (g_device.destroy_instance != NULL) {
            g_device.destroy_instance(g_device.instance, NULL);
        }
        g_device.instance = VK_NULL_HANDLE;
        dlclose(g_device.loader);
        g_device.loader = NULL;
        g_device.ready = -1;
        return MCBOT_RENDER_NO_VULKAN_DEVICE;
    }

    int32_t answer = MCBOT_RENDER_NO_VULKAN_DEVICE;
    for (uint32_t i = 0; i < count; i++) {
        VkPhysicalDeviceProperties props;
        g_device.get_physical_device_properties(devices[i], &props);
        uint32_t families = 0;
        g_device.get_queue_family_properties(devices[i], &families, NULL);
        VkQueueFamilyProperties *queue_props =
            (VkQueueFamilyProperties *)malloc(families * sizeof(VkQueueFamilyProperties));
        if (queue_props == NULL) {
            continue;
        }
        g_device.get_queue_family_properties(devices[i], &families, queue_props);
        uint32_t family = VK_QUEUE_FAMILY_IGNORED;
        for (uint32_t q = 0; q < families; q++) {
            if ((queue_props[q].queueFlags & VK_QUEUE_COMPUTE_BIT) != 0u) {
                family = q;
                break;
            }
        }
        free(queue_props);
        if (family == VK_QUEUE_FAMILY_IGNORED) {
            continue;
        }
        const float priority = 1.0f;
        VkDeviceQueueCreateInfo queue_create;
        memset(&queue_create, 0, sizeof(queue_create));
        queue_create.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO;
        queue_create.queueFamilyIndex = family;
        queue_create.queueCount = 1;
        queue_create.pQueuePriorities = &priority;

        VkDeviceCreateInfo device_create;
        memset(&device_create, 0, sizeof(device_create));
        device_create.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO;
        device_create.queueCreateInfoCount = 1;
        device_create.pQueueCreateInfos = &queue_create;

        if (g_device.create_device(devices[i], &device_create, NULL, &g_device.device) ==
            VK_SUCCESS) {
            g_device.physical = devices[i];
            g_device.queue_family = family;
            g_device.get_device_queue(g_device.device, family, 0, &g_device.queue);
            const char *nul = (const char *)memchr(props.deviceName, '\0', sizeof(props.deviceName));
            size_t name_len = nul != NULL ? (size_t)(nul - props.deviceName) : sizeof(props.deviceName);
            if (name_len >= sizeof(g_device.device_name)) {
                name_len = sizeof(g_device.device_name) - 1u;
            }
            memcpy(g_device.device_name, props.deviceName, name_len);
            g_device.device_name[name_len] = '\0';
            answer = MCBOT_RENDER_OK;
            break;
        }
    }
    free(devices);
    if (answer != MCBOT_RENDER_OK) {
        if (g_device.destroy_instance != NULL) {
            g_device.destroy_instance(g_device.instance, NULL);
        }
        g_device.instance = VK_NULL_HANDLE;
        dlclose(g_device.loader);
        g_device.loader = NULL;
        g_device.ready = -1;
        return answer;
    }
    g_device.ready = 1;
    return MCBOT_RENDER_OK;
}

static int plugin_device_name(uint8_t *out, uint64_t out_len) {
    if (out == NULL && out_len != 0u) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    /* The device is picked lazily, so a query before the first render
     * still finds it; a host with no Vulkan answers the fallback code. */
    const int32_t rc = device_init();
    if (rc != MCBOT_RENDER_OK) {
        return rc;
    }
    const size_t len = strlen(g_device.device_name);
    if (len > out_len) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    memcpy(out, g_device.device_name, len);
    return (int32_t)len;
}

/* ── the plugin contract (scene half) ─────────────────────────────────── */

static int plugin_reset(void) {
    free(g_scene.grid.materials);
    free(g_scene.grid.lights);
    memset(&g_scene, 0, sizeof(g_scene));
    mcbot_render_reset_assets();
    return MCBOT_RENDER_OK;
}

static int plugin_set_camera(const McRenderCamera *camera) {
    if (camera == NULL) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    g_scene.camera.o[0] = camera->ox;
    g_scene.camera.o[1] = camera->oy;
    g_scene.camera.o[2] = camera->oz;
    g_scene.camera.f[0] = camera->fx;
    g_scene.camera.f[1] = camera->fy;
    g_scene.camera.f[2] = camera->fz;
    g_scene.camera.r[0] = camera->rx;
    g_scene.camera.r[1] = camera->ry;
    g_scene.camera.r[2] = camera->rz;
    g_scene.camera.u[0] = camera->ux;
    g_scene.camera.u[1] = camera->uy;
    g_scene.camera.u[2] = camera->uz;
    g_scene.camera.tan_x = camera->tan_x;
    g_scene.camera.tan_y = camera->tan_y;
    g_scene.have_camera = 1;
    return MCBOT_RENDER_OK;
}

static int plugin_set_world(int32_t min_x, int32_t min_y, int32_t min_z,
                            uint32_t nx, uint32_t ny, uint32_t nz) {
    if (nx == 0u || ny == 0u || nz == 0u ||
        (uint64_t)nx * (uint64_t)ny > (uint64_t)MCBOT_RENDER_MAX_GRID_CELLS ||
        nz > MCBOT_RENDER_MAX_GRID_CELLS) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    if ((uint64_t)nx * (uint64_t)ny * (uint64_t)nz > (uint64_t)MCBOT_RENDER_MAX_GRID_CELLS) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    free(g_scene.grid.materials);
    free(g_scene.grid.lights);
    const uint64_t cells = (uint64_t)nx * (uint64_t)ny * (uint64_t)nz;
    uint32_t *materials = (uint32_t *)calloc((size_t)cells, sizeof(uint32_t));
    uint8_t *lights = (uint8_t *)calloc((size_t)cells, sizeof(uint8_t));
    if (materials == NULL || lights == NULL) {
        free(materials);
        free(lights);
        memset(&g_scene.grid, 0, sizeof(g_scene.grid));
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    g_scene.grid.materials = materials;
    g_scene.grid.lights = lights;
    g_scene.grid.min_x = min_x;
    g_scene.grid.min_y = min_y;
    g_scene.grid.min_z = min_z;
    g_scene.grid.nx = nx;
    g_scene.grid.ny = ny;
    g_scene.grid.nz = nz;
    return MCBOT_RENDER_OK;
}

static int plugin_set_block(uint64_t index, uint16_t block, uint8_t light, uint8_t flags) {
    if (g_scene.grid.materials == NULL) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    const uint64_t cells = (uint64_t)g_scene.grid.nx * (uint64_t)g_scene.grid.ny *
                           (uint64_t)g_scene.grid.nz;
    if (index >= cells) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    g_scene.grid.materials[index] = mcbot_render_material(block, flags);
    g_scene.grid.lights[index] = light > 15u ? 15u : light;
    return MCBOT_RENDER_OK;
}

static int plugin_set_entity(uint32_t id, double min_x, double min_y, double min_z,
                             double max_x, double max_y, double max_z) {
    if (g_scene.entity_count >= MCBOT_RENDER_MAX_ENTITIES) {
        return MCBOT_RENDER_SCENE_FULL;
    }
    Entity *e = &g_scene.entities[g_scene.entity_count++];
    e->id = id;
    e->min[0] = min_x;
    e->min[1] = min_y;
    e->min[2] = min_z;
    e->max[0] = max_x;
    e->max[1] = max_y;
    e->max[2] = max_z;
    return MCBOT_RENDER_OK;
}

static int plugin_set_particle(double x, double y, double z) {
    if (g_scene.particle_count >= MCBOT_RENDER_MAX_PARTICLES) {
        return MCBOT_RENDER_SCENE_FULL;
    }
    Particle *p = &g_scene.particles[g_scene.particle_count++];
    p->p[0] = x;
    p->p[1] = y;
    p->p[2] = z;
    return MCBOT_RENDER_OK;
}

static int plugin_set_sign(double x, double y, double z,
                           const uint8_t *text, uint64_t len) {
    if (g_scene.sign_count >= MCBOT_RENDER_MAX_SIGNS) {
        return MCBOT_RENDER_SCENE_FULL;
    }
    if (text == NULL || len == 0u || len > MCBOT_RENDER_MAX_TEXT_BYTES) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    Sign *s = &g_scene.signs[g_scene.sign_count++];
    s->centre[0] = x;
    s->centre[1] = y;
    s->centre[2] = z;
    memcpy(s->text, text, len);
    s->text[len] = '\0';
    s->len = len;
    return MCBOT_RENDER_OK;
}

static int plugin_set_assets_dir(const uint8_t *dir, uint64_t len) {
    if (dir == NULL || len == 0u) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    char path[MCBOT_RENDER_MAX_PATH_BYTES + 1];
    if (len >= sizeof(path)) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    memcpy(path, dir, (size_t)len);
    path[len] = '\0';
    return mcbot_render_load_assets_dir(path);
}


/* ── mesh assembly ────────────────────────────────────────────────────── */

/* The shader's quad: 16 floats (corner 3, edgeA 3, edgeB 3, normal 3,
 * rgb 3, alpha 1). Kept as a plain array so the storage buffer upload is a
 * single memcpy. */
#define QUAD_FLOATS 16u

typedef struct QuadList {
    float *data;      /* quad_count * 16 floats */
    uint32_t count;
    uint32_t cap;
} QuadList;

static int quads_reserve(QuadList *list, uint32_t need) {
    if (need <= list->cap) {
        return 1;
    }
    uint32_t cap = list->cap == 0u ? 64u : list->cap;
    while (cap < need && cap < (1u << 28)) {
        cap *= 2u;
    }
    if (cap < need) {
        return 0;
    }
    float *grown = (float *)realloc(list->data, (size_t)cap * QUAD_FLOATS * sizeof(float));
    if (grown == NULL) {
        return 0;
    }
    list->data = grown;
    list->cap = cap;
    return 1;
}

static void quads_push(QuadList *list, const double corner[3], const double edge_a[3],
                       const double edge_b[3], const double normal[3], double r, double g,
                       double b, double a) {
    if (!quads_reserve(list, list->count + 1u)) {
        return; /* a full buffer drops the quad; the caller sized it up front */
    }
    float *q = list->data + (size_t)list->count * QUAD_FLOATS;
    q[0] = (float)corner[0];
    q[1] = (float)corner[1];
    q[2] = (float)corner[2];
    q[3] = (float)edge_a[0];
    q[4] = (float)edge_a[1];
    q[5] = (float)edge_a[2];
    q[6] = (float)edge_b[0];
    q[7] = (float)edge_b[1];
    q[8] = (float)edge_b[2];
    q[9] = (float)normal[0];
    q[10] = (float)normal[1];
    q[11] = (float)normal[2];
    q[12] = (float)r;
    q[13] = (float)g;
    q[14] = (float)b;
    q[15] = (float)a;
    list->count++;
}

/* Light shade: 15 is fully lit, 0 keeps a floor of 35% so caves still read. */
static double light_shade(uint8_t light) {
    return 0.35 + 0.65 * ((double)light / 15.0);
}

static void shade_rgb(const double rgb[3], uint8_t light, double out[3]) {
    const double shade = light_shade(light);
    for (int i = 0; i < 3; i++) {
        const double v = rgb[i] * shade;
        out[i] = v < 0.0 ? 0.0 : (v > 1.0 ? 1.0 : v);
    }
}

/* Turns the described scene into the flat quad list the shader traces. */
static int32_t build_quads(QuadList *list) {
    list->count = 0;

    if (!g_scene.have_camera) {
        return MCBOT_RENDER_FAILED;
    }

    /* 1. the voxel world, greedy-meshed. Two passes because the count is
     * only known after the first: a small buffer answers "this many". */
    if (g_scene.grid.nx != 0u) {
        const uint32_t need = mcbot_render_greedy_mesh(&g_scene.grid, NULL, 0);
        if (need > 0u && !quads_reserve(list, need)) {
            return MCBOT_RENDER_BAD_ARGUMENT;
        }
        if (need > 0u) {
            McbotRenderQuad *mesh =
                (McbotRenderQuad *)malloc((size_t)need * sizeof(McbotRenderQuad));
            if (mesh == NULL) {
                return MCBOT_RENDER_BAD_ARGUMENT;
            }
            const uint32_t written = mcbot_render_greedy_mesh(&g_scene.grid, mesh, need);
            for (uint32_t i = 0; i < written; i++) {
                double rgb[3];
                mcbot_render_texture_rgb(mesh[i].block, mesh[i].flags, rgb);
                double shaded[3];
                shade_rgb(rgb, mesh[i].light, shaded);
                const double alpha = (mesh[i].flags & MCBOT_RENDER_BLOCK_WATER) != 0u ? 0.55 : 1.0;
                quads_push(list, mesh[i].corner, mesh[i].edge_a, mesh[i].edge_b, mesh[i].normal,
                           shaded[0], shaded[1], shaded[2], alpha);
            }
            free(mesh);
        }
    }

    /* 2. entity boxes: six quads each, flat pale faces with baked light. */
    for (uint32_t i = 0; i < g_scene.entity_count; i++) {
        const Entity *e = &g_scene.entities[i];
        /* Texture hue from the entity id, so different mobs read differently. */
        double rgb[3];
        mcbot_render_block_rgb((uint16_t)(e->id & 0xFFFFu), 0u, rgb);
        double shaded[3];
        shade_rgb(rgb, 15u, shaded);
        static const double faces[6][12] = {
            {0, 0, 0, 0, 1, 0, 0, 0, 1, -1, 0, 0}, {1, 0, 0, 0, 1, 0, 0, 0, 1, 1, 0, 0},
            {0, 0, 0, 1, 0, 0, 0, 0, 1, 0, -1, 0}, {0, 1, 0, 1, 0, 0, 0, 0, 1, 0, 1, 0},
            {0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, -1}, {0, 0, 1, 1, 0, 0, 0, 1, 0, 0, 0, 1},
        };
        for (int f = 0; f < 6; f++) {
            const double *face = faces[f];
            double corner[3];
            double edge_a[3];
            double edge_b[3];
            double normal[3];
            for (int k = 0; k < 3; k++) {
                /* The table encodes each face as a unit cube: local corner
                 * (0/1 per axis), two edge vectors, and the outward normal.
                 * Scaling by the box extents turns it into world space. */
                const double extent = e->max[k] - e->min[k];
                corner[k] = e->min[k] + face[k] * extent;
                edge_a[k] = face[3 + k] * extent;
                edge_b[k] = face[6 + k] * extent;
                normal[k] = face[9 + k];
            }
            quads_push(list, corner, edge_a, edge_b, normal, shaded[0], shaded[1], shaded[2], 1.0);
        }
    }

    /* 3. particles: one camera-facing square per particle. */
    for (uint32_t i = 0; i < g_scene.particle_count; i++) {
        const double *p = g_scene.particles[i].p;
        const double size = 0.15;
        double centre[3];
        double edge_a[3];
        double edge_b[3];
        for (int k = 0; k < 3; k++) {
            centre[k] = p[k] - g_scene.camera.r[k] * size - g_scene.camera.u[k] * size;
            edge_a[k] = g_scene.camera.r[k] * size * 2.0;
            edge_b[k] = g_scene.camera.u[k] * size * 2.0;
        }
        quads_push(list, centre, edge_a, edge_b, g_scene.camera.f, 0.95, 0.85, 0.30, 1.0);
    }

    /* 4. signs: a dark board plus one bright dot quad per lit font cell. */
    for (uint32_t i = 0; i < g_scene.sign_count; i++) {
        const Sign *s = &g_scene.signs[i];
        /* Board: 1 block wide, centred on the sign, facing the camera. */
        double board_w = 1.0;
        double board_h = 0.6;
        double corner[3];
        double edge_a[3];
        double edge_b[3];
        for (int k = 0; k < 3; k++) {
            corner[k] = s->centre[k] - g_scene.camera.r[k] * board_w * 0.5 -
                        g_scene.camera.u[k] * board_h * 0.5;
            edge_a[k] = g_scene.camera.r[k] * board_w;
            edge_b[k] = g_scene.camera.u[k] * board_h;
        }
        quads_push(list, corner, edge_a, edge_b, g_scene.camera.f, 0.12, 0.10, 0.08, 1.0);
        /* Dots: 5x7 glyphs, 6-dot advance, from the text centre outwards. */
        const uint32_t chars = s->len > 12u ? 12u : s->len;
        const double dot = 0.02;
        for (uint32_t c = 0; c < chars; c++) {
            const unsigned char ch = (unsigned char)s->text[c];
            if (ch < 32u || ch > 126u) {
                continue;
            }
            const uint8_t *glyph = kFont5x7[ch - 32u];
            for (int row = 0; row < 7; row++) {
                for (int col = 0; col < 5; col++) {
                    if (((glyph[row] >> (4 - col)) & 1u) == 0u) {
                        continue;
                    }
                    /* Dot position: char cells spread across the board. */
                    const double advance = board_w / (double)chars;
                    const double cx = (c + 0.5) * advance - board_w * 0.5 +
                                      ((double)col - 2.0) * advance / 6.0;
                    const double cy = board_h * 0.5 - ((double)row + 0.5) * board_h / 8.0;
                    double dot_corner[3];
                    double dot_a[3];
                    double dot_b[3];
                    for (int k = 0; k < 3; k++) {
                        dot_corner[k] = s->centre[k] + g_scene.camera.r[k] * (cx - dot) +
                                         g_scene.camera.u[k] * (cy - dot);
                        dot_a[k] = g_scene.camera.r[k] * dot * 2.0;
                        dot_b[k] = g_scene.camera.u[k] * dot * 2.0;
                    }
                    quads_push(list, dot_corner, dot_a, dot_b, g_scene.camera.f, 0.95, 0.95, 0.85,
                               1.0);
                }
            }
        }
    }
    return MCBOT_RENDER_OK;
}

/* ── the render ──────────────────────────────────────────────────────── */

/* A host-visible, host-coherent buffer: upload and readback both map it. */
typedef struct Buffer {
    VkBuffer buffer;
    VkDeviceMemory memory;
    void *mapped;
} Buffer;

/* Creates one and maps it; answers 0 (with nothing half-made) on refusal. */
static int make_buffer(const DeviceFns *vk, Buffer *out, VkDeviceSize size, uint32_t usage) {
    out->buffer = VK_NULL_HANDLE;
    out->memory = VK_NULL_HANDLE;
    out->mapped = NULL;

    VkBufferCreateInfo buffer_create;
    memset(&buffer_create, 0, sizeof(buffer_create));
    buffer_create.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
    buffer_create.size = size;
    buffer_create.usage = usage;
    if (vk->create_buffer(g_device.device, &buffer_create, NULL, &out->buffer) != VK_SUCCESS) {
        return 0;
    }
    VkMemoryRequirements requirements;
    vk->get_buffer_memory_requirements(g_device.device, out->buffer, &requirements);
    VkPhysicalDeviceMemoryProperties memory;
    g_device.get_physical_device_memory_properties(g_device.physical, &memory);
    uint32_t type = 0xFFFFFFFFu;
    for (uint32_t t = 0; t < memory.memoryTypeCount; t++) {
        if ((requirements.memoryTypeBits & (1u << t)) != 0u &&
            (memory.memoryTypes[t].propertyFlags & VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT) != 0u &&
            (memory.memoryTypes[t].propertyFlags & VK_MEMORY_PROPERTY_HOST_COHERENT_BIT) != 0u) {
            type = t;
            break;
        }
    }
    if (type == 0xFFFFFFFFu) {
        vk->destroy_buffer(g_device.device, out->buffer, NULL);
        out->buffer = VK_NULL_HANDLE;
        return 0;
    }
    VkMemoryAllocateInfo allocate;
    memset(&allocate, 0, sizeof(allocate));
    allocate.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
    allocate.allocationSize = requirements.size;
    allocate.memoryTypeIndex = type;
    if (vk->allocate_memory(g_device.device, &allocate, NULL, &out->memory) != VK_SUCCESS ||
        vk->bind_buffer_memory(g_device.device, out->buffer, out->memory, 0) != VK_SUCCESS ||
        vk->map_memory(g_device.device, out->memory, 0, requirements.size, 0, &out->mapped) !=
            VK_SUCCESS) {
        return 0; /* the caller's cleanup frees whatever was made */
    }
    return 1;
}

static int plugin_render(uint8_t *rgba, uint64_t rgba_len, uint32_t width, uint32_t height) {
    if (rgba == NULL || width == 0u || height == 0u || width > 8192u || height > 8192u) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    if (rgba_len < (uint64_t)width * (uint64_t)height * 4u) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    int32_t rc = device_init();
    if (rc != MCBOT_RENDER_OK) {
        return rc;
    }
    QuadList list;
    memset(&list, 0, sizeof(list));
    rc = build_quads(&list);
    if (rc != MCBOT_RENDER_OK) {
        free(list.data);
        return rc;
    }
    if (list.count == 0u) {
        free(list.data);
        return MCBOT_RENDER_FAILED;
    }
    const DeviceFns vk = device_fns();
    const uint64_t pixels = (uint64_t)width * (uint64_t)height;
    const VkDeviceSize quad_bytes = (VkDeviceSize)list.count * (VkDeviceSize)QUAD_FLOATS * sizeof(float);
    const VkDeviceSize out_bytes = (VkDeviceSize)pixels * sizeof(uint32_t);

    VkCommandPool pool = VK_NULL_HANDLE;
    VkCommandBuffer cmd = VK_NULL_HANDLE;
    VkShaderModule module = VK_NULL_HANDLE;
    VkDescriptorSetLayout set_layout = VK_NULL_HANDLE;
    VkPipelineLayout pipeline_layout = VK_NULL_HANDLE;
    VkPipeline pipeline = VK_NULL_HANDLE;
    VkDescriptorPool descriptor_pool = VK_NULL_HANDLE;
    VkDescriptorSet set = VK_NULL_HANDLE;
    int32_t answer = MCBOT_RENDER_FAILED;
    Buffer in_params = {VK_NULL_HANDLE, VK_NULL_HANDLE, NULL};
    Buffer in_quads = {VK_NULL_HANDLE, VK_NULL_HANDLE, NULL};
    Buffer out_pixels = {VK_NULL_HANDLE, VK_NULL_HANDLE, NULL};

    if (!make_buffer(&vk, &in_params, sizeof(float) * 20u, VK_BUFFER_USAGE_UNIFORM_BUFFER_BIT) ||
        !make_buffer(&vk, &in_quads, quad_bytes, VK_BUFFER_USAGE_STORAGE_BUFFER_BIT) ||
        !make_buffer(&vk, &out_pixels, out_bytes, VK_BUFFER_USAGE_STORAGE_BUFFER_BIT)) {
        goto done;
    }

    /* fill the uniforms */
    {
        float u[20];
        double sky[3];
        mcbot_render_sky_rgb(sky);
        u[0] = (float)g_scene.camera.o[0];
        u[1] = (float)g_scene.camera.o[1];
        u[2] = (float)g_scene.camera.o[2];
        u[3] = (float)g_scene.camera.f[0];
        u[4] = (float)g_scene.camera.f[1];
        u[5] = (float)g_scene.camera.f[2];
        u[6] = (float)g_scene.camera.r[0];
        u[7] = (float)g_scene.camera.r[1];
        u[8] = (float)g_scene.camera.r[2];
        u[9] = (float)g_scene.camera.u[0];
        u[10] = (float)g_scene.camera.u[1];
        u[11] = (float)g_scene.camera.u[2];
        u[12] = (float)g_scene.camera.tan_x;
        u[13] = (float)g_scene.camera.tan_y;
        u[14] = (float)width;
        u[15] = (float)height;
        u[16] = (float)list.count;
        u[17] = (float)sky[0];
        u[18] = (float)sky[1];
        u[19] = (float)sky[2];
        memcpy(in_params.mapped, u, sizeof(u));
        memcpy(in_quads.mapped, list.data, (size_t)quad_bytes);
        memset(out_pixels.mapped, 0, (size_t)out_bytes);
    }

    VkShaderModuleCreateInfo shader_create;
    memset(&shader_create, 0, sizeof(shader_create));
    shader_create.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO;
    shader_create.codeSize = sizeof(mcbot_render_shader_code);
    shader_create.pCode = mcbot_render_shader_code;
    if (vk.create_shader_module(g_device.device, &shader_create, NULL, &module) != VK_SUCCESS) {
        goto done;
    }

    const VkDescriptorSetLayoutBinding bindings[3] = {
        {0, VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
        {1, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
        {2, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
    };
    VkDescriptorSetLayoutCreateInfo layout_create;
    memset(&layout_create, 0, sizeof(layout_create));
    layout_create.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO;
    layout_create.bindingCount = 3;
    layout_create.pBindings = bindings;
    if (vk.create_descriptor_set_layout(g_device.device, &layout_create, NULL, &set_layout) !=
        VK_SUCCESS) {
        goto done;
    }

    VkPipelineLayoutCreateInfo pipeline_layout_create;
    memset(&pipeline_layout_create, 0, sizeof(pipeline_layout_create));
    pipeline_layout_create.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO;
    pipeline_layout_create.setLayoutCount = 1;
    pipeline_layout_create.pSetLayouts = &set_layout;
    if (vk.create_pipeline_layout(g_device.device, &pipeline_layout_create, NULL,
                                  &pipeline_layout) != VK_SUCCESS) {
        goto done;
    }

    VkComputePipelineCreateInfo pipeline_create;
    memset(&pipeline_create, 0, sizeof(pipeline_create));
    pipeline_create.sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO;
    pipeline_create.stage.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
    pipeline_create.stage.stage = VK_SHADER_STAGE_COMPUTE_BIT;
    pipeline_create.stage.module = module;
    pipeline_create.stage.pName = "main";
    pipeline_create.layout = pipeline_layout;
    if (vk.create_compute_pipelines(g_device.device, VK_NULL_HANDLE, 1, &pipeline_create, NULL,
                                    &pipeline) != VK_SUCCESS) {
        goto done;
    }

    const VkDescriptorPoolSize pool_sizes[2] = {
        {VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER, 1},
        {VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 2},
    };
    VkDescriptorPoolCreateInfo pool_create;
    memset(&pool_create, 0, sizeof(pool_create));
    pool_create.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO;
    pool_create.maxSets = 1;
    pool_create.poolSizeCount = 2;
    pool_create.pPoolSizes = pool_sizes;
    if (vk.create_descriptor_pool(g_device.device, &pool_create, NULL, &descriptor_pool) !=
        VK_SUCCESS) {
        goto done;
    }
    VkDescriptorSetAllocateInfo set_allocate;
    memset(&set_allocate, 0, sizeof(set_allocate));
    set_allocate.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
    set_allocate.descriptorPool = descriptor_pool;
    set_allocate.descriptorSetCount = 1;
    set_allocate.pSetLayouts = &set_layout;
    if (vk.allocate_descriptor_sets(g_device.device, &set_allocate, &set) != VK_SUCCESS) {
        goto done;
    }
    const VkDescriptorBufferInfo params_info = {in_params.buffer, 0, sizeof(float) * 20u};
    const VkDescriptorBufferInfo quads_info = {in_quads.buffer, 0, quad_bytes};
    const VkDescriptorBufferInfo out_info = {out_pixels.buffer, 0, out_bytes};
    const VkWriteDescriptorSet writes[3] = {
        {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, NULL, set, 0, 0, 1, VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER, NULL, &params_info, NULL},
        {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, NULL, set, 1, 0, 1, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, NULL, &quads_info, NULL},
        {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, NULL, set, 2, 0, 1, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, NULL, &out_info, NULL},
    };
    vk.update_descriptor_sets(g_device.device, 3, writes, 0, NULL);

    VkCommandPoolCreateInfo pool_create_info;
    memset(&pool_create_info, 0, sizeof(pool_create_info));
    pool_create_info.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
    pool_create_info.queueFamilyIndex = g_device.queue_family;
    if (vk.create_command_pool(g_device.device, &pool_create_info, NULL, &pool) != VK_SUCCESS) {
        goto done;
    }
    VkCommandBufferAllocateInfo cmd_allocate;
    memset(&cmd_allocate, 0, sizeof(cmd_allocate));
    cmd_allocate.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
    cmd_allocate.commandPool = pool;
    cmd_allocate.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cmd_allocate.commandBufferCount = 1;
    if (vk.allocate_command_buffers(g_device.device, &cmd_allocate, &cmd) != VK_SUCCESS) {
        goto done;
    }
    VkCommandBufferBeginInfo begin;
    memset(&begin, 0, sizeof(begin));
    begin.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
    begin.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    if (vk.begin_command_buffer(cmd, &begin) != VK_SUCCESS) {
        goto done;
    }
    vk.cmd_bind_pipeline(cmd, VK_PIPELINE_BIND_POINT_COMPUTE, pipeline);
    vk.cmd_bind_descriptor_sets(cmd, VK_PIPELINE_BIND_POINT_COMPUTE, pipeline_layout, 0, 1, &set, 0,
                                NULL);
    /* 8x8 workgroups, per the shader's LocalSize. */
    vk.cmd_dispatch(cmd, (width + 7u) / 8u, (height + 7u) / 8u, 1u);
    /* The output is host-visible and coherent, so a queue idle is the only
     * sync a single submission needs - no barriers to pretend to need. */
    if (vk.end_command_buffer(cmd) != VK_SUCCESS) {
        goto done;
    }
    VkSubmitInfo submit;
    memset(&submit, 0, sizeof(submit));
    submit.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
    submit.commandBufferCount = 1;
    submit.pCommandBuffers = &cmd;
    if (vk.queue_submit(g_device.queue, 1, &submit, VK_NULL_HANDLE) != VK_SUCCESS ||
        vk.queue_wait_idle(g_device.queue) != VK_SUCCESS) {
        goto done;
    }

    /* read back RGBA8 */
    memcpy(rgba, out_pixels.mapped, (size_t)out_bytes);
    answer = MCBOT_RENDER_OK;

done:
    if (vk.free_memory != NULL) {
        const Buffer *buffers[3] = {&in_params, &in_quads, &out_pixels};
        for (int i = 0; i < 3; i++) {
            const Buffer *b = buffers[i];
            if (b->mapped != NULL) {
                vk.unmap_memory(g_device.device, b->memory);
            }
            if (b->memory != VK_NULL_HANDLE) {
                vk.free_memory(g_device.device, b->memory, NULL);
            }
            if (b->buffer != VK_NULL_HANDLE) {
                vk.destroy_buffer(g_device.device, b->buffer, NULL);
            }
        }
    }
    if (pool != VK_NULL_HANDLE) {
        if (cmd != VK_NULL_HANDLE && vk.free_command_buffers != NULL) {
            vk.free_command_buffers(g_device.device, pool, 1, &cmd);
        }
        if (vk.destroy_command_pool != NULL) {
            vk.destroy_command_pool(g_device.device, pool, NULL);
        }
    }
    if (pipeline != VK_NULL_HANDLE) {
        vk.destroy_pipeline(g_device.device, pipeline, NULL);
    }
    if (pipeline_layout != VK_NULL_HANDLE) {
        vk.destroy_pipeline_layout(g_device.device, pipeline_layout, NULL);
    }
    if (set_layout != VK_NULL_HANDLE) {
        vk.destroy_descriptor_set_layout(g_device.device, set_layout, NULL);
    }
    if (module != VK_NULL_HANDLE) {
        vk.destroy_shader_module(g_device.device, module, NULL);
    }
    if (descriptor_pool != VK_NULL_HANDLE) {
        vk.destroy_descriptor_pool(g_device.device, descriptor_pool, NULL);
    }
    free(list.data);
    return answer;
}

static int plugin_shutdown(void) {
    free(g_scene.grid.materials);
    free(g_scene.grid.lights);
    memset(&g_scene, 0, sizeof(g_scene));
    mcbot_render_reset_assets();
    if (g_device.ready == 1) {
        g_device.destroy_device(g_device.device, NULL);
        g_device.destroy_instance(g_device.instance, NULL);
    }
    if (g_device.loader != NULL) {
        dlclose(g_device.loader);
    }
    memset(&g_device, 0, sizeof(g_device));
    return MCBOT_RENDER_OK;
}

/* The one exported symbol: the checked descriptor the loader calls through.
 * Camera doubles and McRenderCamera share the 14-double layout this struct
 * was defined with, so plugin_set_camera can copy it in one go. */
static const McRenderPlugin kPlugin = {
    MCBOT_RENDER_PLUGIN_MAGIC,
    MCBOT_RENDER_PLUGIN_ABI_VERSION,
    MCBOT_RENDER_CAP_VULKAN | MCBOT_RENDER_CAP_WATER | MCBOT_RENDER_CAP_ENTITIES |
        MCBOT_RENDER_CAP_PARTICLES | MCBOT_RENDER_CAP_SIGNS | MCBOT_RENDER_CAP_ASSETS_DIR,
    0u,
    plugin_reset,
    plugin_set_camera,
    plugin_set_world,
    plugin_set_block,
    plugin_set_entity,
    plugin_set_particle,
    plugin_set_sign,
    plugin_set_assets_dir,
    plugin_render,
    plugin_device_name,
    plugin_shutdown,
};

_Static_assert(sizeof(Camera) == sizeof(McRenderCamera),
              "McRenderCamera must mirror the plugin's Camera layout");

const McRenderPlugin *mcbot_render_plugin_entry(void) {
    return &kPlugin;
}