#ifndef MCBOT_RENDER_VULKAN_CORE_H
#define MCBOT_RENDER_VULKAN_CORE_H

/*
 * The slice of Vulkan 1.0 this plugin speaks, declared by hand.
 *
 * The build must not depend on a Vulkan SDK: the plugin dlopen()s the
 * loader at runtime (libvulkan.so.1 / libvulkan.1.dylib) and resolves every
 * function through vkGetInstanceProcAddr / vkGetDeviceProcAddr, exactly like
 * the loader it mirrors. What follows is the minimal, stable surface of the
 * Vulkan 1.0 spec this file needs - types, constants and function pointer
 * typedefs - nothing else. If a future revision needs more, it is added
 * here, from the spec, in the same shape.
 *
 * Names keep the vk spelling so the calls read like the spec; the guard
 * keeps an SDK header from ever conflicting (we never include one).
 */

#include <stdint.h>
#include <stddef.h>

#if defined(__APPLE__) || defined(_WIN32)
#define VKAPI_ATTR
#define VKAPI_CALL
#define VKAPI_PTR
#else
#define VKAPI_ATTR
#define VKAPI_CALL
#define VKAPI_PTR
#endif

typedef enum VkResult { VK_SUCCESS = 0, VK_NOT_READY = 1, VK_TIMEOUT = 2,
                        VK_EVENT_SET = 3, VK_EVENT_RESET = 4, VK_INCOMPLETE = 5,
                        VK_ERROR_OUT_OF_HOST_MEMORY = -1, VK_ERROR_OUT_OF_DEVICE_MEMORY = -2,
                        VK_ERROR_INITIALIZATION_FAILED = -3, VK_ERROR_DEVICE_LOST = -4,
                        VK_ERROR_MEMORY_MAP_FAILED = -5, VK_ERROR_LAYER_NOT_PRESENT = -6,
                        VK_ERROR_EXTENSION_NOT_PRESENT = -7, VK_ERROR_FEATURE_NOT_PRESENT = -8,
                        VK_ERROR_TOO_MANY_OBJECTS = -9, VK_ERROR_FORMAT_NOT_SUPPORTED = -10 } VkResult;

typedef uint32_t VkFlags;
/* StructureType values this file uses, from the Vulkan 1.0 spec. */
typedef enum VkStructureType { VK_STRUCTURE_TYPE_APPLICATION_INFO = 0,
                               VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO = 1,
                               VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO = 2,
                               VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO = 3,
                               VK_STRUCTURE_TYPE_SUBMIT_INFO = 4,
                               VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO = 5,
                               VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO = 8,
                               VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO = 12,
                               VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO = 13,
                               VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO = 14,
                               VK_STRUCTURE_TYPE_BUFFER_MEMORY_BARRIER = 21,
                               VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO = 18,
                               VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO = 20,
                               VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO = 22,
                               VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO = 23,
                               VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO = 25,
                               VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO = 27,
                               VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO = 28,
                               VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET = 30,
                               VK_STRUCTURE_TYPE_FENCE_CREATE_INFO = 35 } VkStructureType;

typedef uint32_t VkBool32;

typedef uint64_t VkDeviceSize;
typedef void *VkHandle;

typedef struct VkInstance_T *VkInstance;
typedef struct VkPhysicalDevice_T *VkPhysicalDevice;
typedef struct VkPipelineCache_T *VkPipelineCache;
typedef struct VkDevice_T *VkDevice;
typedef struct VkQueue_T *VkQueue;
typedef struct VkCommandPool_T *VkCommandPool;
typedef struct VkCommandBuffer_T *VkCommandBuffer;
typedef struct VkBuffer_T *VkBuffer;
typedef struct VkDeviceMemory_T *VkDeviceMemory;
typedef struct VkShaderModule_T *VkShaderModule;
typedef struct VkDescriptorSetLayout_T *VkDescriptorSetLayout;
typedef struct VkPipelineLayout_T *VkPipelineLayout;
typedef struct VkPipeline_T *VkPipeline;
typedef struct VkDescriptorPool_T *VkDescriptorPool;
typedef struct VkDescriptorSet_T *VkDescriptorSet;
typedef struct VkFence_T *VkFence;

typedef enum VkPipelineStageFlagBits { VK_PIPELINE_STAGE_ALL_COMMANDS_BIT = 0x00008000u } VkPipelineStageFlagBits;
typedef enum VkAccessFlagBits { VK_ACCESS_SHADER_WRITE_BIT = 0x00000040u,
                                VK_ACCESS_SHADER_READ_BIT = 0x00000020u,
                                VK_ACCESS_TRANSFER_READ_BIT = 0x00000800u,
                                VK_ACCESS_TRANSFER_WRITE_BIT = 0x00001000u,
                                VK_ACCESS_HOST_READ_BIT = 0x00004000u } VkAccessFlagBits;
typedef enum VkQueueFlagBits { VK_QUEUE_COMPUTE_BIT = 0x00000002u } VkQueueFlagBits;
typedef enum VkMemoryPropertyFlagBits { VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT = 0x00000002u,
                                        VK_MEMORY_PROPERTY_HOST_COHERENT_BIT = 0x00000004u } VkMemoryPropertyFlagBits;
typedef enum VkBufferUsageFlagBits { VK_BUFFER_USAGE_STORAGE_BUFFER_BIT = 0x00000020u,
                                     VK_BUFFER_USAGE_UNIFORM_BUFFER_BIT = 0x00000010u,
                                     VK_BUFFER_USAGE_TRANSFER_DST_BIT = 0x00000004u,
                                     VK_BUFFER_USAGE_TRANSFER_SRC_BIT = 0x00000002u } VkBufferUsageFlagBits;
typedef enum VkDescriptorType { VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER = 6,
                                VK_DESCRIPTOR_TYPE_STORAGE_BUFFER = 7 } VkDescriptorType;
typedef enum VkShaderStageFlagBits { VK_SHADER_STAGE_COMPUTE_BIT = 0x00000020u } VkShaderStageFlagBits;
typedef enum VkDescriptorPoolCreateFlagBits { VK_DESCRIPTOR_POOL_CREATE_FREE_DESCRIPTOR_SET_BIT = 0x00000001u } VkDescriptorPoolCreateFlagBits;
typedef enum VkCommandBufferUsageFlagBits { VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT = 0x00000001u } VkCommandBufferUsageFlagBits;
typedef enum VkSharingMode { VK_SHARING_MODE_EXCLUSIVE = 0 } VkSharingMode;
typedef enum VkPhysicalDeviceType { VK_PHYSICAL_DEVICE_TYPE_CPU = 4 } VkPhysicalDeviceType;
typedef enum VkFormat { VK_FORMAT_UNDEFINED = 0 } VkFormat;
typedef enum VkImageTiling { VK_IMAGE_TILING_OPTIMAL = 0 } VkImageTiling;
typedef enum VkImageType { VK_IMAGE_TYPE_2D = 1 } VkImageType;
typedef enum VkImageUsageFlags { VK_IMAGE_USAGE_TRANSFER_SRC_BIT = 0x00000004u } VkImageUsageFlags;
typedef enum VkSampleCountFlagBits { VK_SAMPLE_COUNT_1_BIT = 0x00000001u } VkSampleCountFlagBits;
typedef enum VkMemoryHeapFlagBits { VK_MEMORY_HEAP_DEVICE_LOCAL_BIT = 0x00000001u } VkMemoryHeapFlagBits;

#define VK_QUEUE_FAMILY_IGNORED 0xFFFFFFFFu
#define VK_MAX_PHYSICAL_DEVICE_NAME_SIZE 256
#define VK_WHOLE_SIZE 0xFFFFFFFFFFFFFFFFull
#define VK_NULL_HANDLE ((void *)0)

typedef char VkExtensionName[256];

typedef struct VkApplicationInfo {
    VkStructureType sType;
    const void *pNext;
    const char *pApplicationName;
    uint32_t applicationVersion;
    const char *pEngineName;
    uint32_t engineVersion;
    uint32_t apiVersion;
} VkApplicationInfo;

typedef struct VkInstanceCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    const void *pApplicationInfo;
    uint32_t enabledLayerCount;
    const char *const *ppEnabledLayerNames;
    uint32_t enabledExtensionCount;
    const char *const *ppEnabledExtensionNames;
} VkInstanceCreateInfo;

typedef struct VkDeviceQueueCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t queueFamilyIndex;
    uint32_t queueCount;
    const float *pQueuePriorities;
} VkDeviceQueueCreateInfo;

typedef struct VkDeviceCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t queueCreateInfoCount;
    const VkDeviceQueueCreateInfo *pQueueCreateInfos;
    uint32_t enabledLayerCount;
    const char *const *ppEnabledLayerNames;
    uint32_t enabledExtensionCount;
    const char *const *ppEnabledExtensionNames;
    const void *pEnabledFeatures;
} VkDeviceCreateInfo;

typedef struct VkQueueFamilyProperties {
    VkFlags queueFlags;
    uint32_t queueCount;
    uint32_t timestampValidBits;
    uint32_t minImageTransferGranularity[3];
} VkQueueFamilyProperties;

/* Full Vulkan 1.0 VkPhysicalDeviceLimits (504 bytes, 8-byte aligned on LP64).
 * Kept exact in size and alignment so vkGetPhysicalDeviceProperties never
 * overflows the caller's stack. */
typedef struct VkPhysicalDeviceLimits {
    uint64_t opaque_words[63];
} VkPhysicalDeviceLimits;

typedef struct VkPhysicalDeviceSparseProperties {
    VkBool32 residencyStandard2DBlockShape;
    VkBool32 residencyStandard2DMultisampleBlockShape;
    VkBool32 residencyStandard3DBlockShape;
    VkBool32 residencyAlignedMipSize;
    VkBool32 residencyNonResidentStrict;
} VkPhysicalDeviceSparseProperties;
typedef struct VkPhysicalDeviceMemoryProperties {
    uint32_t memoryTypeCount;
    struct { VkFlags propertyFlags; uint32_t heapIndex; } memoryTypes[32];
    uint32_t memoryHeapCount;
    struct { VkDeviceSize size; VkFlags flags; } memoryHeaps[16];
} VkPhysicalDeviceMemoryProperties;

typedef struct VkMemoryAllocateInfo {
    VkStructureType sType;
    const void *pNext;
    VkDeviceSize allocationSize;
    uint32_t memoryTypeIndex;
} VkMemoryAllocateInfo;

typedef struct VkMemoryRequirements { VkDeviceSize size; VkDeviceSize alignment; uint32_t memoryTypeBits; } VkMemoryRequirements;

typedef struct VkBufferCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    VkDeviceSize size;
    uint32_t usage; /* VkBufferUsageFlagBits */
    VkSharingMode sharingMode;
    uint32_t queueFamilyIndexCount;
    const uint32_t *pQueueFamilyIndices;
} VkBufferCreateInfo;

typedef struct VkCommandPoolCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t queueFamilyIndex;
} VkCommandPoolCreateInfo;

typedef struct VkCommandBufferAllocateInfo {
    VkStructureType sType;
    const void *pNext;
    VkCommandPool commandPool;
    uint32_t level;
    uint32_t commandBufferCount;
} VkCommandBufferAllocateInfo;

typedef struct VkCommandBufferBeginInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    const void *pInheritanceInfo;
} VkCommandBufferBeginInfo;

typedef struct VkSubmitInfo {
    VkStructureType sType;
    const void *pNext;
    uint32_t waitSemaphoreCount;
    const void *pWaitSemaphores;
    const uint64_t *pWaitDstStageMask;
    uint32_t commandBufferCount;
    const VkCommandBuffer *pCommandBuffers;
    uint32_t signalSemaphoreCount;
    const void *pSignalSemaphores;
} VkSubmitInfo;

typedef struct VkFenceCreateInfo { VkStructureType sType; const void *pNext; VkFlags flags; } VkFenceCreateInfo;

typedef struct VkShaderModuleCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    size_t codeSize;
    const uint32_t *pCode;
} VkShaderModuleCreateInfo;

typedef struct VkDescriptorSetLayoutBinding {
    uint32_t binding;
    VkDescriptorType descriptorType;
    uint32_t descriptorCount;
    VkShaderStageFlagBits stageFlags;
    const void *pImmutableSamplers;
} VkDescriptorSetLayoutBinding;

typedef struct VkDescriptorSetLayoutCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t bindingCount;
    const VkDescriptorSetLayoutBinding *pBindings;
} VkDescriptorSetLayoutCreateInfo;

typedef struct VkPipelineLayoutCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t setLayoutCount;
    const VkDescriptorSetLayout *pSetLayouts;
    uint32_t pushConstantRangeCount;
    const void *pPushConstantRanges;
} VkPipelineLayoutCreateInfo;

typedef struct VkPipelineShaderStageCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    VkShaderStageFlagBits stage;
    VkShaderModule module;
    const char *pName;
    const void *pSpecializationInfo;
} VkPipelineShaderStageCreateInfo;

typedef struct VkComputePipelineCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    VkPipelineShaderStageCreateInfo stage;
    VkPipelineLayout layout;
    VkHandle basePipelineHandle;
    int32_t basePipelineIndex;
} VkComputePipelineCreateInfo;

typedef struct VkDescriptorPoolSize { VkDescriptorType type; uint32_t descriptorCount; } VkDescriptorPoolSize;

typedef struct VkDescriptorPoolCreateInfo {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t maxSets;
    uint32_t poolSizeCount;
    const VkDescriptorPoolSize *pPoolSizes;
} VkDescriptorPoolCreateInfo;

typedef struct VkDescriptorSetAllocateInfo {
    VkStructureType sType;
    const void *pNext;
    VkDescriptorPool descriptorPool;
    uint32_t descriptorSetCount;
    const VkDescriptorSetLayout *pSetLayouts;
} VkDescriptorSetAllocateInfo;

typedef struct VkDescriptorBufferInfo { VkBuffer buffer; VkDeviceSize offset; VkDeviceSize range; } VkDescriptorBufferInfo;

typedef struct VkWriteDescriptorSet {
    VkStructureType sType;
    const void *pNext;
    VkDescriptorSet dstSet;
    uint32_t dstBinding;
    uint32_t dstArrayElement;
    uint32_t descriptorCount;
    VkDescriptorType descriptorType;
    const void *pImageInfo;          /* union: one of the next three */
    const VkDescriptorBufferInfo *pBufferInfo;
    const void *pTexelBufferView;
} VkWriteDescriptorSet;

typedef struct VkBufferMemoryBarrier {
    VkStructureType sType;
    const void *pNext;
    uint32_t srcAccessMask;
    uint32_t dstAccessMask;
    uint32_t srcQueueFamilyIndex;
    uint32_t dstQueueFamilyIndex;
    VkBuffer buffer;
    VkDeviceSize offset;
    VkDeviceSize size;
} VkBufferMemoryBarrier;

typedef struct VkPhysicalDeviceProperties {
    uint32_t apiVersion;
    uint32_t driverVersion;
    uint32_t vendorID;
    uint32_t deviceID;
    VkPhysicalDeviceType deviceType;
    char deviceName[VK_MAX_PHYSICAL_DEVICE_NAME_SIZE];
    uint8_t pipelineCacheUUID[16];
    VkPhysicalDeviceLimits limits;
    VkPhysicalDeviceSparseProperties sparseProperties;
} VkPhysicalDeviceProperties;

_Static_assert(sizeof(VkPhysicalDeviceLimits) == 504u, "VkPhysicalDeviceLimits must be 504 bytes");
_Static_assert(sizeof(VkPhysicalDeviceSparseProperties) == 20u,
               "VkPhysicalDeviceSparseProperties must be 20 bytes");
_Static_assert(sizeof(VkPhysicalDeviceProperties) == 824u,
               "VkPhysicalDeviceProperties must be 824 bytes");
_Static_assert(offsetof(VkPhysicalDeviceProperties, deviceName) == 20u,
               "VkPhysicalDeviceProperties.deviceName offset must be 20");
_Static_assert(offsetof(VkPhysicalDeviceProperties, limits) == 296u,
               "VkPhysicalDeviceProperties.limits offset must be 296");

/* Command buffer level 0 = primary. */
#define VK_COMMAND_BUFFER_LEVEL_PRIMARY 0
/* Pipeline bind point 1 = compute. */
#define VK_PIPELINE_BIND_POINT_COMPUTE 1

typedef void *(VKAPI_PTR *PFN_vkGetInstanceProcAddr)(VkInstance instance, const char *pName);
typedef void *(VKAPI_PTR *PFN_vkGetDeviceProcAddr)(VkDevice device, const char *pName);

typedef VkResult (VKAPI_PTR *PFN_vkCreateInstance)(const VkInstanceCreateInfo *pCreateInfo,
                                                   const void *pAllocator, VkInstance *pInstance);
typedef void (VKAPI_PTR *PFN_vkDestroyInstance)(VkInstance instance, const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkEnumeratePhysicalDevices)(VkInstance instance,
                                                             uint32_t *pPhysicalDeviceCount,
                                                             VkPhysicalDevice *pPhysicalDevices);
typedef void (VKAPI_PTR *PFN_vkGetPhysicalDeviceProperties)(VkPhysicalDevice physicalDevice,
                                                            VkPhysicalDeviceProperties *pProperties);
typedef void (VKAPI_PTR *PFN_vkGetPhysicalDeviceQueueFamilyProperties)(
    VkPhysicalDevice physicalDevice, uint32_t *pQueueFamilyPropertyCount,
    VkQueueFamilyProperties *pQueueFamilyProperties);
typedef void (VKAPI_PTR *PFN_vkGetPhysicalDeviceMemoryProperties)(
    VkPhysicalDevice physicalDevice, VkPhysicalDeviceMemoryProperties *pMemoryProperties);
typedef VkResult (VKAPI_PTR *PFN_vkCreateDevice)(VkPhysicalDevice physicalDevice,
                                                 const VkDeviceCreateInfo *pCreateInfo,
                                                 const void *pAllocator, VkDevice *pDevice);
typedef void (VKAPI_PTR *PFN_vkDestroyDevice)(VkDevice device, const void *pAllocator);
typedef void (VKAPI_PTR *PFN_vkGetDeviceQueue)(VkDevice device, uint32_t queueFamilyIndex,
                                               uint32_t queueIndex, VkQueue *pQueue);
typedef VkResult (VKAPI_PTR *PFN_vkCreateCommandPool)(VkDevice device,
                                                      const VkCommandPoolCreateInfo *pCreateInfo,
                                                      const void *pAllocator,
                                                      VkCommandPool *pCommandPool);
typedef void (VKAPI_PTR *PFN_vkDestroyCommandPool)(VkDevice device, VkCommandPool commandPool,
                                                   const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkAllocateCommandBuffers)(
    VkDevice device, const VkCommandBufferAllocateInfo *pAllocateInfo,
    VkCommandBuffer *pCommandBuffers);
typedef void (VKAPI_PTR *PFN_vkFreeCommandBuffers)(VkDevice device, VkCommandPool commandPool,
                                                   uint32_t commandBufferCount,
                                                   const VkCommandBuffer *pCommandBuffers);
typedef VkResult (VKAPI_PTR *PFN_vkBeginCommandBuffer)(VkCommandBuffer commandBuffer,
                                                       const VkCommandBufferBeginInfo *pBeginInfo);
typedef VkResult (VKAPI_PTR *PFN_vkEndCommandBuffer)(VkCommandBuffer commandBuffer);
typedef void (VKAPI_PTR *PFN_vkCmdBindPipeline)(VkCommandBuffer commandBuffer,
                                                uint32_t pipelineBindPoint, VkPipeline pipeline);
typedef void (VKAPI_PTR *PFN_vkCmdBindDescriptorSets)(VkCommandBuffer commandBuffer,
                                                      uint32_t pipelineBindPoint,
                                                      VkPipelineLayout layout, uint32_t firstSet,
                                                      uint32_t descriptorSetCount,
                                                      const VkDescriptorSet *pDescriptorSets,
                                                      uint32_t dynamicOffsetCount,
                                                      const uint32_t *pDynamicOffsets);
typedef void (VKAPI_PTR *PFN_vkCmdDispatch)(VkCommandBuffer commandBuffer, uint32_t groupCountX,
                                            uint32_t groupCountY, uint32_t groupCountZ);
typedef void (VKAPI_PTR *PFN_vkCmdPipelineBarrier)(
    VkCommandBuffer commandBuffer, uint32_t srcStageMask, uint32_t dstStageMask,
    uint32_t dependencyFlags, uint32_t memoryBarrierCount, const void *pMemoryBarriers,
    uint32_t bufferMemoryBarrierCount, const VkBufferMemoryBarrier *pBufferMemoryBarriers,
    uint32_t imageMemoryBarrierCount, const void *pImageMemoryBarriers);
typedef VkResult (VKAPI_PTR *PFN_vkQueueSubmit)(VkQueue queue, uint32_t submitCount,
                                                const VkSubmitInfo *pSubmits, VkFence fence);
typedef VkResult (VKAPI_PTR *PFN_vkQueueWaitIdle)(VkQueue queue);
typedef VkResult (VKAPI_PTR *PFN_vkCreateBuffer)(VkDevice device, const VkBufferCreateInfo *pCreateInfo,
                                                 const void *pAllocator, VkBuffer *pBuffer);
typedef void (VKAPI_PTR *PFN_vkDestroyBuffer)(VkDevice device, VkBuffer buffer,
                                              const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkAllocateMemory)(VkDevice device,
                                                   const VkMemoryAllocateInfo *pAllocateInfo,
                                                   const void *pAllocator, VkDeviceMemory *pMemory);
typedef void (VKAPI_PTR *PFN_vkFreeMemory)(VkDevice device, VkDeviceMemory memory,
                                           const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkBindBufferMemory)(VkDevice device, VkBuffer buffer,
                                                     VkDeviceMemory memory, VkDeviceSize memoryOffset);
typedef void (VKAPI_PTR *PFN_vkGetBufferMemoryRequirements)(VkDevice device, VkBuffer buffer,
                                                            VkMemoryRequirements *pMemoryRequirements);
typedef VkResult (VKAPI_PTR *PFN_vkMapMemory)(VkDevice device, VkDeviceMemory memory,
                                              VkDeviceSize offset, VkDeviceSize size,
                                              VkFlags flags, void **ppData);
typedef void (VKAPI_PTR *PFN_vkUnmapMemory)(VkDevice device, VkDeviceMemory memory);
typedef VkResult (VKAPI_PTR *PFN_vkCreateShaderModule)(VkDevice device,
                                                       const VkShaderModuleCreateInfo *pCreateInfo,
                                                       const void *pAllocator,
                                                       VkShaderModule *pShaderModule);
typedef void (VKAPI_PTR *PFN_vkDestroyShaderModule)(VkDevice device, VkShaderModule shaderModule,
                                                    const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkCreateDescriptorSetLayout)(
    VkDevice device, const VkDescriptorSetLayoutCreateInfo *pCreateInfo,
    const void *pAllocator, VkDescriptorSetLayout *pSetLayout);
typedef void (VKAPI_PTR *PFN_vkDestroyDescriptorSetLayout)(VkDevice device,
                                                           VkDescriptorSetLayout descriptorSetLayout,
                                                           const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkCreatePipelineLayout)(VkDevice device,
                                                         const VkPipelineLayoutCreateInfo *pCreateInfo,
                                                         const void *pAllocator,
                                                         VkPipelineLayout *pPipelineLayout);
typedef void (VKAPI_PTR *PFN_vkDestroyPipelineLayout)(VkDevice device,
                                                      VkPipelineLayout pipelineLayout,
                                                      const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkCreateComputePipelines)(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkComputePipelineCreateInfo *pCreateInfos, const void *pAllocator,
    VkPipeline *pPipelines);
typedef void (VKAPI_PTR *PFN_vkDestroyPipeline)(VkDevice device, VkPipeline pipeline,
                                                const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkCreateDescriptorPool)(VkDevice device,
                                                         const VkDescriptorPoolCreateInfo *pCreateInfo,
                                                         const void *pAllocator,
                                                         VkDescriptorPool *pDescriptorPool);
typedef void (VKAPI_PTR *PFN_vkDestroyDescriptorPool)(VkDevice device,
                                                      VkDescriptorPool descriptorPool,
                                                      const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkAllocateDescriptorSets)(
    VkDevice device, const VkDescriptorSetAllocateInfo *pAllocateInfo,
    VkDescriptorSet *pDescriptorSets);
typedef void (VKAPI_PTR *PFN_vkUpdateDescriptorSets)(VkDevice device, uint32_t descriptorWriteCount,
                                                     const VkWriteDescriptorSet *pDescriptorWrites,
                                                     uint32_t descriptorCopyCount,
                                                     const void *pDescriptorCopies);
typedef VkResult (VKAPI_PTR *PFN_vkCreateFence)(VkDevice device, const VkFenceCreateInfo *pCreateInfo,
                                                const void *pAllocator, VkFence *pFence);
typedef void (VKAPI_PTR *PFN_vkDestroyFence)(VkDevice device, VkFence fence, const void *pAllocator);
typedef VkResult (VKAPI_PTR *PFN_vkResetFences)(VkDevice device, uint32_t fenceCount,
                                                const VkFence *pFences);
typedef VkResult (VKAPI_PTR *PFN_vkWaitForFences)(VkDevice device, uint32_t fenceCount,
                                                  const VkFence *pFences, VkBool32 waitAll,
                                                  uint64_t timeout);

#endif /* MCBOT_RENDER_VULKAN_CORE_H */
