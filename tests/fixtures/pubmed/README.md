# Offline PubMed transport fixtures

These are curated, reduced ESearch/EFetch XML documents, not live response captures.
The two bibliographic identifiers, titles and DOI associations refer to real articles:

- PMID 16199517, Subramanian et al., *Gene set enrichment analysis: a knowledge-based
  approach for interpreting genome-wide expression profiles* (2005),
  DOI `10.1073/pnas.0506580102`, https://pubmed.ncbi.nlm.nih.gov/16199517/.
- PMID 25605792, Ritchie et al., *limma powers differential expression analyses for
  RNA-sequencing and microarray studies* (2015), DOI `10.1093/nar/gkv007`,
  https://pubmed.ncbi.nlm.nih.gov/25605792/.

The AbstractText fields explicitly contain authored fixture summaries, not quotations
from either article. The limma record includes a synthetic instruction attack for
testing data containment. No GEO association with either paper is asserted. Test
and manual transports read these XML bytes and exercise the real broker/parser APIs;
they never acquire PubMed or GEO data over the network.
