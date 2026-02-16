/**
 * Attachment Handling Module
 * Extracts and validates attachments from Gmail messages
 * Designed to be extensible for Phase 2 custom extraction logic
 */

/**
 * Extracts valid attachments from a Gmail message
 * Filters by allowed file types configured in CONFIG
 * @param {GmailMessage} message - Gmail message object
 * @return {Array<Object>} Array of attachment objects with metadata
 */
function extractAttachments(message) {
  try {
    const attachments = message.getAttachments();
    const validAttachments = [];

    if (!attachments || attachments.length === 0) {
      Logger.log('[AttachmentHandler] No attachments found in message');
      return validAttachments;
    }

    Logger.log(`[AttachmentHandler] Found ${attachments.length} attachment(s)`);

    // Validate and collect valid attachments
    for (let i = 0; i < attachments.length; i++) {
      const attachment = attachments[i];
      if (validateAttachment(attachment)) {
        validAttachments.push({
          blob: attachment,
          name: attachment.getName(),
          type: attachment.getContentType(),
          size: attachment.getSize()
        });
      }
    }

    Logger.log(`[AttachmentHandler] ${validAttachments.length} valid attachment(s)`);
    return validAttachments;

  } catch (error) {
    Logger.log(`[AttachmentHandler] Error extracting attachments: ${error.message}`);
    throw error;
  }
}

/**
 * Validates an attachment against allowed file types
 * Checks both content type and file extension (fallback for generic MIME types)
 * @param {GmailAttachment} attachment - Attachment object
 * @return {boolean} True if attachment is valid, false otherwise
 */
function validateAttachment(attachment) {
  try {
    const contentType = attachment.getContentType();
    const name = attachment.getName();
    const allowedTypes = CONFIG.drive.allowedFileTypes;

    // Check content type first
    let isAllowedType = allowedTypes.some(type => {
      return contentType.toLowerCase().includes(type.toLowerCase()) ||
             contentType === type;
    });

    // Fallback: Check file extension for generic content types (e.g., application/octet-stream)
    if (!isAllowedType && isGenericContentType(contentType)) {
      const extension = getExtension(name).toLowerCase();
      isAllowedType = isAllowedExtension(extension);

      if (isAllowedType) {
        Logger.log(`[AttachmentHandler] Accepted by extension: ${name} (${extension}) despite generic content type (${contentType})`);
      }
    }

    if (!isAllowedType) {
      Logger.log(`[AttachmentHandler] Skipping invalid type: ${name} (${contentType})`);
      return false;
    }

    // Check file size (optional, prevent huge files)
    const size = attachment.getSize();
    const maxSize = 25 * 1024 * 1024; // 25 MB limit
    if (size > maxSize) {
      Logger.log(`[AttachmentHandler] Skipping large file: ${name} (${size} bytes)`);
      return false;
    }

    Logger.log(`[AttachmentHandler] Valid attachment: ${name} (${contentType}, ${size} bytes)`);
    return true;

  } catch (error) {
    Logger.log(`[AttachmentHandler] Error validating attachment: ${error.message}`);
    return false;
  }
}

/**
 * Checks if content type is generic/ambiguous
 * @param {string} contentType - MIME content type
 * @return {boolean} True if generic content type
 */
function isGenericContentType(contentType) {
  const genericTypes = [
    'application/octet-stream',
    'application/binary',
    'application/unknown',
    'text/plain'
  ];

  return genericTypes.some(type => contentType.toLowerCase().includes(type));
}

/**
 * Checks if file extension is allowed based on CONFIG
 * @param {string} extension - File extension with dot (e.g., ".pdf")
 * @return {boolean} True if extension is allowed
 */
function isAllowedExtension(extension) {
  const allowedExtensions = {
    '.pdf': true,
    '.png': true,
    '.jpg': true,
    '.jpeg': true
  };

  return allowedExtensions[extension] === true;
}

/**
 * Gets attachment by index from message
 * @param {GmailMessage} message - Gmail message object
 * @param {number} index - Attachment index
 * @return {GmailAttachment} Attachment object or null
 */
function getAttachmentByIndex(message, index) {
  try {
    const attachments = message.getAttachments();
    if (index >= 0 && index < attachments.length) {
      return attachments[index];
    }
    return null;
  } catch (error) {
    Logger.log(`[AttachmentHandler] Error getting attachment by index: ${error.message}`);
    return null;
  }
}

/**
 * Counts total attachments in a message
 * @param {GmailMessage} message - Gmail message object
 * @return {number} Number of attachments
 */
function countAttachments(message) {
  try {
    const attachments = message.getAttachments();
    return attachments ? attachments.length : 0;
  } catch (error) {
    Logger.log(`[AttachmentHandler] Error counting attachments: ${error.message}`);
    return 0;
  }
}

// NOTE: Phase 2 Custom Extraction Extension Point
// Future functionality for extracting receipts from email body (URLs, HTML-to-PDF, etc.)
// will be added here with minimal changes to existing code
//
// Planned functions:
// - extractFromEmailBody(message, senderEmail) - Route to appropriate extractor
// - extractFromUrls(message, urlPattern) - Download PDFs from URLs in email body
// - convertHtmlToPdf(message, selector) - Convert email HTML to PDF
//
// These will return the same attachment object format for seamless integration

// ============================================================================
// PHASE 2: CUSTOM EXTRACTION IMPLEMENTATION
// ============================================================================

/**
 * Main entry point for custom extraction
 * Routes to appropriate extraction method based on sender configuration
 * @param {GmailMessage} message - Gmail message object
 * @return {Array<Object>} Array of attachment objects (same format as extractAttachments)
 */
function extractFromEmailBody(message) {
  try {
    if (!CONFIG.customExtraction || !CONFIG.customExtraction.enabled) {
      Logger.log('[CustomExtraction] Custom extraction is disabled');
      return [];
    }

    const sender = message.getFrom();
    Logger.log(`[CustomExtraction] Attempting custom extraction for sender: ${sender}`);

    // Find matching rule for this sender
    const rule = findExtractionRule(sender);
    if (!rule) {
      Logger.log(`[CustomExtraction] No extraction rule found for sender: ${sender}`);
      return [];
    }

    Logger.log(`[CustomExtraction] Using rule: ${rule.name}`);

    // Route to appropriate extraction method
    switch (rule.method) {
      case 'url-to-api':
        return extractFromUrlToApi(message, rule);

      case 'url-to-pdf':
        return extractFromUrlToPdf(message, rule);

      default:
        Logger.log(`[CustomExtraction] Unknown extraction method: ${rule.method}`);
        return [];
    }

  } catch (error) {
    Logger.log(`[CustomExtraction] Error in extractFromEmailBody: ${error.message}`);
    return [];
  }
}

/**
 * Finds extraction rule matching the sender email
 * @param {string} senderEmail - Full sender email address
 * @return {Object|null} Matching rule or null
 */
function findExtractionRule(senderEmail) {
  if (!CONFIG.customExtraction || !CONFIG.customExtraction.rules) {
    return null;
  }

  const rules = CONFIG.customExtraction.rules;
  for (let i = 0; i < rules.length; i++) {
    const rule = rules[i];
    // Check if sender matches (supports partial matching like '@domain.com')
    if (senderEmail.indexOf(rule.sender) !== -1) {
      return rule;
    }
  }

  return null;
}

/**
 * Extracts UUID from URL and downloads PDF from API
 * Used for emails that contain a link to a page with a download button
 * @param {GmailMessage} message - Gmail message object
 * @param {Object} rule - Extraction rule configuration
 * @return {Array<Object>} Array of attachment objects
 */
function extractFromUrlToApi(message, rule) {
  try {
    Logger.log(`[CustomExtraction] Extracting using url-to-api method`);

    // Get email body (try HTML first, fall back to plain text)
    const body = message.getBody() || message.getPlainBody();
    if (!body) {
      Logger.log('[CustomExtraction] Email body is empty');
      return [];
    }

    // Extract UUID using regex pattern
    const regex = new RegExp(rule.urlPattern, 'i');
    const match = body.match(regex);

    if (!match || match.length < 2) {
      Logger.log(`[CustomExtraction] No URL match found with pattern: ${rule.urlPattern}`);
      return [];
    }

    let uuid = match[1];
    Logger.log(`[CustomExtraction] Extracted value: ${uuid}`);

    // If base64 decoding is required, decode the captured group
    if (rule.requiresBase64Decode) {
      try {
        Logger.log('[CustomExtraction] Base64 decoding enabled, decoding...');
        const decoded = Utilities.base64Decode(uuid, Utilities.Charset.UTF_8);
        const decodedString = Utilities.newBlob(decoded).getDataAsString();
        Logger.log(`[CustomExtraction] Decoded string: ${decodedString}`);

        // Now extract UUID from the decoded URL
        const uuidPattern = /uid=([a-f0-9-]+)/i;
        const uuidMatch = decodedString.match(uuidPattern);

        if (!uuidMatch || uuidMatch.length < 2) {
          Logger.log('[CustomExtraction] Could not extract UUID from decoded URL');
          return [];
        }

        uuid = uuidMatch[1];
        Logger.log(`[CustomExtraction] Extracted UUID from decoded URL: ${uuid}`);
      } catch (decodeError) {
        Logger.log(`[CustomExtraction] Base64 decode error: ${decodeError.message}`);
        return [];
      }
    }

    // Build API endpoint
    const apiUrl = rule.apiEndpoint.replace('{UUID}', uuid);
    Logger.log(`[CustomExtraction] Downloading from: ${apiUrl}`);

    // Download PDF from API
    // Include headers to mimic browser request (API may validate Referer)
    const response = UrlFetchApp.fetch(apiUrl, {
      headers: {
        'Referer': `https://mei-avivim.digitalnow.co.il/invoice.html?uid=${uuid}`,
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
      },
      muteHttpExceptions: true,
      followRedirects: true
    });

    const responseCode = response.getResponseCode();
    if (responseCode !== 200) {
      Logger.log(`[CustomExtraction] API request failed with status: ${responseCode}`);
      return [];
    }

    const contentType = response.getContentType();
    Logger.log(`[CustomExtraction] Downloaded content type: ${contentType}`);

    // Verify content type
    if (contentType.indexOf(rule.expectedContentType) === -1) {
      Logger.log(`[CustomExtraction] Unexpected content type. Expected: ${rule.expectedContentType}, Got: ${contentType}`);
      return [];
    }

    // Create blob from downloaded content
    const blob = response.getBlob();
    const filename = generateFilenameForCustomExtraction(message, rule, uuid);
    blob.setName(filename);

    Logger.log(`[CustomExtraction] Successfully downloaded: ${filename} (${blob.getSize()} bytes)`);

    // Return in same format as extractAttachments
    return [{
      blob: blob,
      name: filename,
      type: contentType,
      size: blob.getSize(),
      customExtracted: true // Flag to indicate this was custom extracted
    }];

  } catch (error) {
    Logger.log(`[CustomExtraction] Error in extractFromUrlToApi: ${error.message}`);
    return [];
  }
}

/**
 * Extracts PDF directly from URL
 * Used for emails that contain a direct link to a PDF
 * @param {GmailMessage} message - Gmail message object
 * @param {Object} rule - Extraction rule configuration
 * @return {Array<Object>} Array of attachment objects
 */
function extractFromUrlToPdf(message, rule) {
  try {
    Logger.log(`[CustomExtraction] Extracting using url-to-pdf method`);

    // Get email body
    const body = message.getBody() || message.getPlainBody();
    if (!body) {
      Logger.log('[CustomExtraction] Email body is empty');
      return [];
    }

    // Extract URL using regex pattern
    const regex = new RegExp(rule.urlPattern, 'i');
    const match = body.match(regex);

    if (!match) {
      Logger.log(`[CustomExtraction] No URL match found with pattern: ${rule.urlPattern}`);
      return [];
    }

    const url = match[0]; // Full URL
    const identifier = match[1] || ''; // First capture group (optional)
    Logger.log(`[CustomExtraction] Extracted URL: ${url}`);

    // Download PDF directly
    const response = UrlFetchApp.fetch(url, {
      muteHttpExceptions: true,
      followRedirects: true
    });

    const responseCode = response.getResponseCode();
    if (responseCode !== 200) {
      Logger.log(`[CustomExtraction] URL fetch failed with status: ${responseCode}`);
      return [];
    }

    const contentType = response.getContentType();
    Logger.log(`[CustomExtraction] Downloaded content type: ${contentType}`);

    // Verify content type
    if (contentType.indexOf(rule.expectedContentType) === -1) {
      Logger.log(`[CustomExtraction] Unexpected content type. Expected: ${rule.expectedContentType}, Got: ${contentType}`);
      return [];
    }

    // Create blob from downloaded content
    const blob = response.getBlob();
    const filename = generateFilenameForCustomExtraction(message, rule, identifier);
    blob.setName(filename);

    Logger.log(`[CustomExtraction] Successfully downloaded: ${filename} (${blob.getSize()} bytes)`);

    // Return in same format as extractAttachments
    return [{
      blob: blob,
      name: filename,
      type: contentType,
      size: blob.getSize(),
      customExtracted: true
    }];

  } catch (error) {
    Logger.log(`[CustomExtraction] Error in extractFromUrlToPdf: ${error.message}`);
    return [];
  }
}

/**
 * Generates filename for custom extracted files
 * @param {GmailMessage} message - Gmail message object
 * @param {Object} rule - Extraction rule configuration
 * @param {string} identifier - Extracted identifier (UUID, ID, etc.)
 * @return {string} Generated filename
 */
function generateFilenameForCustomExtraction(message, rule, identifier) {
  try {
    const date = message.getDate();
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');

    // Sanitize rule name for filename
    const sanitizedName = rule.name.replace(/[^a-zA-Z0-9-]/g, '-').toLowerCase();

    // Build filename with date, rule name, and identifier
    const filename = `${year}-${month}-${day}-${sanitizedName}-${identifier}.pdf`;

    Logger.log(`[CustomExtraction] Generated filename: ${filename}`);
    return filename;

  } catch (error) {
    Logger.log(`[CustomExtraction] Error generating filename: ${error.message}`);
    // Fallback filename
    return `custom-extraction-${Date.now()}.pdf`;
  }
}

